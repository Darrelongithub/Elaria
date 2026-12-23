"""Scoped tab transport: the coordinator-side browser-link client.

Implements the #222 protocol (as amended by both manager reviews)
against the `BrowserHost` seam in `contract.py`: explicit owner
designation, immutable session-scoped bindings (multiple tabs per
session), trusted-storage identity validation enforced from the stored
binding, write-ahead attempt/batch ledgers, complete-scan readback,
ambiguity → UNCERTAIN + session stop, ordered portions with logical
batch reservation, and hash/length-only audit records. The transport
has no activate/focus/keyboard operation; all page effects go through
the host seam's probe/read/compose operations in the designated tab.
"""

from __future__ import annotations

import copy
import functools
import threading
import uuid
from contextlib import nullcontext
from dataclasses import asdict, dataclass, replace

from .storage import DispatchGuardBusy

from .contract import (
    AUDIT_RING,
    MAX_DEADLINE_SECONDS,
    MAX_MESSAGE_CHARS,
    MAX_READ_BATCH,
    MAX_TOTAL_CHARS,
    MAX_TTL_SECONDS,
    POLL_INTERVAL_SECONDS,
    PORTION_CHARS,
    READBACK_MAX_UTF16_UNITS,
    AckLost,
    BindOutcome,
    BrowserHost,
    Clock,
    DictStorage,
    HostError,
    PreDispatchRefused,
    ReadOutcome,
    RealClock,
    SendOutcome,
    SendState,
    SessionStorage,
    TabBinding,
    check_attempt_id,
    check_reason,
    check_seconds,
    check_single_draft_capacity,
    portion_plan,
    portion_size,
    text_hash,
    utf16_units,
    valid_conversation_key,
    validate_portion,
    validate_text,
)


class _StateSnapshot(dict):
    """A loaded transport state plus its provenance for `_save`.

    `_base` is the stored state as loaded (before any local latch
    union); `_pending_audit_rows` are the rows appended via `_audit`
    on this snapshot. `_save` diffs the candidate against `_base`
    and applies only those changes onto the *current* stored state
    under a lock, so a stale worker can neither resurrect a stop it
    pre-dates nor overwrite a concurrent durable ledger/batch row.
    The attributes are not dict items, so JSON storage never sees
    them.
    """

    _base: dict
    _pending_audit_rows: list


@dataclass
class _Attempt:
    attempt_id: str
    session_id: str
    binding_id: str
    text_hash: str
    state: str  # dispatched|confirmed|refused|uncertain
    reason: str = ""
    node_id: int | None = None
    pre_cursor: int = 0
    page_instance_id: str = ""
    external_own_at_dispatch: int = 0
    dispatch_evidence: str = ""


def _exclusive_delivery(*, recovery=False):
    """Serialize delivery/recovery while leaving Stop independently responsive."""
    def decorate(method):
        @functools.wraps(method)
        def wrapped(self, *args, **kwargs):
            binding = None if recovery else (args[0] if args else kwargs.get("binding"))
            attempt = None if recovery else (kwargs.get("attempt_id") or
                                               (args[1] if len(args) > 1 and
                                                method.__name__ == "reconcile" else ""))
            if not self._delivery_lock.acquire(blocking=False):
                if recovery:
                    raise HostError("send_in_progress")
                return SendOutcome(SendState.REFUSED, "send_in_progress", attempt)
            try:
                try:
                    guard_fn = getattr(self._storage, "dispatch_guard", None)
                    guard = guard_fn() if callable(guard_fn) else nullcontext()
                    guard.__enter__()
                except DispatchGuardBusy:
                    if recovery:
                        raise HostError("send_in_progress") from None
                    return SendOutcome(SendState.REFUSED, "send_in_progress", attempt)
                except Exception as exc:
                    if recovery:
                        raise HostError("dispatch_guard_unavailable") from exc
                    session = getattr(binding, "session_id", None)
                    if session:
                        self.latch_stop(session, "dispatch_guard_unavailable")
                        try:
                            state = self._load()
                            self._audit(state, "stop", session_id=session,
                                        reason="dispatch_guard_unavailable")
                            self._save(state)
                        except Exception:
                            # Storage may itself be broken; the local latch
                            # still prevents this transport from dispatching.
                            pass
                    return SendOutcome(SendState.STOPPED, "dispatch_guard_unavailable", attempt)
                try:
                    return method(self, *args, **kwargs)
                finally:
                    guard.__exit__(None, None, None)
            finally:
                try:
                    self._finish_pending_coordinator_release()
                finally:
                    self._delivery_lock.release()
        return wrapped
    return decorate


def _exclusive_frozen_admin(method):
    """No coordinator may still mutate fan-outs during owner review/archive."""
    @functools.wraps(method)
    def wrapped(self, session_id, *args, **kwargs):
        self.acquire_coordinator_lease(session_id)
        try:
            return method(self, session_id, *args, **kwargs)
        finally:
            self.release_coordinator_lease(session_id)
    return wrapped


class ScopedTabTransport:
    """Policy owner for designated-tab reads/sends.

    State lives in session storage and is re-read on every operation,
    so a host-process restart loses nothing except an in-flight poll
    (which becomes UNCERTAIN, never retried).
    """

    def __init__(
        self,
        host: BrowserHost,
        *,
        clock: Clock | None = None,
        storage: SessionStorage | None = None,
    ) -> None:
        self._host = host
        self._clock = clock or RealClock()
        self._storage = storage or DictStorage()
        # Serializes storage read/merge/write in `_save` (short
        # critical sections only — never held across host calls).
        # `_local_stopped` is the immediate, nonblocking latch: it is
        # unioned into every load/merge, so a stop is visible to all
        # threads at once even before its durable write/host
        # notification completes (which may block, e.g. a fallback
        # channel waiting on an in-flight request).
        self._state_lock = threading.RLock()
        self._delivery_lock = threading.Lock()
        self._coordinator_lock = threading.Lock()
        self._coordinator_guard = None
        self._coordinator_session = None
        self._coordinator_release_pending = False
        self._coordinator_activities = 0
        self._local_stop_lock = threading.Lock()
        self._local_stopped: dict[str, str] = {}
        # Hide a receipt while its storage write is in flight. Stop must
        # remain nonblocking even when storage is slow.
        self._pending_confirmations: dict[str, dict] = {}
        # NOTE: there are deliberately NO transport-level evidence
        # overrides. Long-message evidence exists only per registered
        # destination binding (register_long_message_evidence registry)
        # plus explicit per-call send() kwargs for direct Z callers.
        # The read-only aggregate properties below are diagnostics
        # derived from that registry; dispatch never consults them,
        # so no global flag can authorize a send to any tab.

    def acquire_coordinator_lease(self, session_id: str) -> None:
        """Reserve this store for one coordinator, before its restart checks."""
        if type(session_id) is not str or not session_id or len(session_id) > 128:
            raise ValueError("invalid session_id")
        with self._coordinator_lock:
            if self._coordinator_guard is not None:
                raise HostError("coordinator_in_progress")
            factory = getattr(self._storage, "coordinator_guard", None)
            guard = factory() if callable(factory) else nullcontext()
            try:
                guard.__enter__()
            except DispatchGuardBusy as exc:
                raise HostError("coordinator_in_progress") from exc
            except Exception as exc:
                raise HostError("coordinator_guard_unavailable") from exc
            self._coordinator_guard = guard
            self._coordinator_session = session_id
            self._coordinator_release_pending = False

    def _finish_pending_coordinator_release(self) -> None:
        # Caller holds the delivery lock, preventing a send/recovery from
        # starting before the coordinator guard has been released.
        with self._coordinator_lock:
            if (self._coordinator_release_pending and self._coordinator_guard is not None
                    and self._coordinator_activities == 0):
                self._coordinator_guard.__exit__(None, None, None)
                self._coordinator_guard = None
                self._coordinator_session = None
                self._coordinator_release_pending = False

    def begin_coordinator_activity(self, session_id: str) -> None:
        with self._coordinator_lock:
            if (self._coordinator_session != session_id or self._coordinator_guard is None
                    or self._coordinator_release_pending):
                raise HostError("coordinator_stopped")
            self._coordinator_activities += 1

    def end_coordinator_activity(self, session_id: str) -> None:
        with self._coordinator_lock:
            if self._coordinator_session != session_id or self._coordinator_activities < 1:
                raise HostError("coordinator_activity_mismatch")
            self._coordinator_activities -= 1
        self._try_finish_coordinator_release()

    def _try_finish_coordinator_release(self) -> None:
        if self._delivery_lock.acquire(blocking=False):
            try:
                self._finish_pending_coordinator_release()
            finally:
                self._delivery_lock.release()

    def release_coordinator_lease(self, session_id: str) -> None:
        """Release after durable Stop; defer while a dispatch is in flight."""
        with self._coordinator_lock:
            if self._coordinator_session != session_id or self._coordinator_guard is None:
                return
            self._coordinator_release_pending = True
        self._try_finish_coordinator_release()

    # -- storage ---------------------------------------------------------------

    @staticmethod
    def _normalize_state(raw) -> dict:
        state = copy.deepcopy(raw) if isinstance(raw, dict) else {}
        for key in ("bindings", "batches", "stopped", "ledger", "long_evidence", "fanouts", "fanout_reviews", "archived_fanouts"):
            if not isinstance(state.get(key), dict):
                state[key] = {}
        if not isinstance(state.get("audit"), list):
            state["audit"] = []
        return state

    def _local_stopped_snapshot(self) -> dict:
        with self._local_stop_lock:
            return dict(self._local_stopped)

    def latch_stop(self, session_id: str, reason: str = "owner_stop") -> bool:
        """Engage the in-memory stop latch immediately (nonblocking).

        Returns True if this call newly latched the session. The
        latch is unioned into every `_load`/`_save`, so concurrent
        workers fail closed at their next gate even while the
        durable write or the host notification is still in flight.
        """
        check_reason(reason)
        if type(session_id) is not str or not session_id:
            return False
        with self._local_stop_lock:
            if session_id in self._local_stopped:
                return False
            self._local_stopped[session_id] = reason
            return True

    def _load(self, *, include_pending: bool = False) -> dict:
        state = _StateSnapshot(
            self._normalize_state(self._storage.get("state")))
        state._base = copy.deepcopy(dict(state))
        state._pending_audit_rows = []
        with self._local_stop_lock:
            for session_id, reason in self._local_stopped.items():
                state["stopped"].setdefault(session_id, reason)
            if not include_pending:
                for attempt_id, entry in state["ledger"].items():
                    if not isinstance(entry, dict):
                        continue
                    prior = self._pending_confirmations.get(attempt_id)
                    if prior is not None:
                        state["ledger"][attempt_id] = copy.deepcopy(prior)
                        # A later save of this snapshot must not interpret
                        # the hidden provisional receipt as an edit.
                        state._base["ledger"][attempt_id] = copy.deepcopy(prior)
                    elif entry.get("receipt_pending") is True:
                        # A new process cannot know whether this provisional
                        # receipt raced Stop or an interrupted write.
                        entry["state"] = "uncertain"
                        entry["reason"] = "receipt_interrupted"
                        entry["node_id"] = None
        return state

    @staticmethod
    def _binding_fingerprint(binding: TabBinding) -> str:
        return text_hash(
            repr(
                (
                    binding.session_id,
                    binding.tab_id,
                    binding.origin,
                    binding.conversation_key,
                    binding.page_instance_id,
                    binding.expires_at,
                )
            )
        )

    def register_long_message_evidence(
        self,
        binding: TabBinding,
        *,
        single_draft_capacity_chars: int | None = None,
        continuation_verified: bool = False,
    ) -> dict:
        """Register pilot-measured long-message evidence for ONE binding.

        This is the shared O/Z seam: O's coordinator never passes
        capacity/continuation kwargs itself, so the owner-supervised
        pilot registers measured evidence here (after designation,
        before relay start) and `send()` consults it. Evidence is
        bound to the exact immutable binding (fingerprint incl.
        expiry) and dies with the binding/session stop. Registration
        re-validates the binding like every other operation; a
        validation problem stops the session (fail closed).
        """
        capacity = (
            None
            if single_draft_capacity_chars is None
            else check_single_draft_capacity(single_draft_capacity_chars)
        )
        if type(continuation_verified) is not bool:
            raise TypeError("continuation_verified must be a literal bool")
        state = self._load()
        problem = self._validate(state, binding)
        if problem is not None:
            self._fail(state, binding, problem)
            return {"ok": False, "reason": problem}
        state = self._load()
        state["long_evidence"][binding.binding_id] = {
            "fingerprint": self._binding_fingerprint(binding),
            "single_draft_capacity_chars": capacity,
            "continuation_verified": continuation_verified,
        }
        self._audit(
            state,
            "evidence_register",
            session_id=binding.session_id,
            continuation_verified=continuation_verified,
        )
        self._save(state)
        return {"ok": True, "reason": "ok"}

    def _stored_long_evidence(self, state: dict, binding: TabBinding) -> dict:
        entry = state.get("long_evidence", {}).get(binding.binding_id)
        if not isinstance(entry, dict):
            return {}
        if entry.get("fingerprint") != self._binding_fingerprint(binding):
            return {}
        return entry

    def _stored_binding(self, state: dict, binding_id: str) -> TabBinding | None:
        """Trusted stored destination for a binding_id, or None."""
        stored = state.get("bindings", {}).get(binding_id)
        if not isinstance(stored, dict):
            return None
        try:
            return TabBinding(
                binding_id=binding_id,
                session_id=stored["session_id"],
                tab_id=stored["tab_id"],
                origin=stored["origin"],
                conversation_key=stored["conversation_key"],
                page_instance_id=stored["page_instance_id"],
                expires_at=stored["expires_at"],
            )
        except (KeyError, TypeError):
            return None

    def _live_evidence_entry(self, state: dict, binding_id: str) -> dict | None:
        """Registry entry iff its binding is stored, fingerprint-exact,
        unexpired, and its session is not stopped. Else None."""
        entry = state.get("long_evidence", {}).get(binding_id)
        if not isinstance(entry, dict):
            return None
        stored_binding = self._stored_binding(state, binding_id)
        if stored_binding is None:
            return None
        if entry.get("fingerprint") != self._binding_fingerprint(stored_binding):
            return None
        if stored_binding.session_id in state.get("stopped", {}):
            return None
        if self._clock.now() > stored_binding.expires_at:
            return None
        return entry

    def long_message_evidence(self, binding: TabBinding) -> dict | None:
        """Explicit per-destination evidence query (the O/Z contract).

        Exact public shape (coordinated with O's coordinator, which
        validates every field against the destination binding):
        returns ``None`` when no live registered evidence exists for
        this binding — absent, fingerprint-mismatched (stored or
        presented), expired, or session-stopped — and otherwise a
        dict with exactly::

            binding_id, session_id, tab_id, conversation_key,
            expires_at, single_draft_capacity_chars (int | None),
            continuation_verified (literal bool)

        Identity fields come from the TRUSTED STORED binding record,
        never from the presented object, and the presented binding's
        fingerprint must match the registered one (a forged/extended
        copy gets None). Read-only and side-effect free. Dispatch
        (`send`) re-checks the same registry per destination.
        """
        binding_id = getattr(binding, "binding_id", None)
        if not isinstance(binding_id, str) or not binding_id:
            return None
        state = self._load()
        stored_binding = self._stored_binding(state, binding_id)
        if stored_binding is None:
            return None
        entry = self._live_evidence_entry(state, binding_id)
        if entry is None:
            return None
        try:
            presented_fp = self._binding_fingerprint(binding)
        except (AttributeError, TypeError):
            return None
        if entry.get("fingerprint") != presented_fp:
            return None
        capacity = entry.get("single_draft_capacity_chars")
        return {
            "binding_id": stored_binding.binding_id,
            "session_id": stored_binding.session_id,
            "tab_id": stored_binding.tab_id,
            "conversation_key": stored_binding.conversation_key,
            "expires_at": stored_binding.expires_at,
            "single_draft_capacity_chars": capacity
            if type(capacity) is int and 1 <= capacity <= MAX_TOTAL_CHARS
            else None,
            "continuation_verified": entry.get("continuation_verified") is True,
        }

    @property
    def single_draft_max_chars(self) -> int:
        """Read-only diagnostic aggregate (NOT dispatch authority).

        Minimum live registered per-binding capacity, or
        PORTION_CHARS (2000) when no live evidence exists. The
        coordinator never trusts global attributes (O f3eaa8f) and
        `send()` never consults this property; per-binding registry
        evidence is the only capacity authority. No setter exists —
        assignment raises AttributeError by design.
        """
        state = self._load()
        caps = []
        for binding_id in state.get("long_evidence", {}):
            entry = self._live_evidence_entry(state, binding_id)
            if entry is not None and type(entry.get("single_draft_capacity_chars")) is int:
                caps.append(entry["single_draft_capacity_chars"])
        return min(caps) if caps else PORTION_CHARS

    @property
    def continuation_verified(self) -> bool:
        """Read-only diagnostic aggregate (NOT dispatch authority).

        True iff any live per-binding registry entry verifies
        continuation (literal True only). Never consulted by
        `send()` and never trusted by the coordinator as evidence
        for any specific destination; no setter exists.
        """
        state = self._load()
        for binding_id in state.get("long_evidence", {}):
            entry = self._live_evidence_entry(state, binding_id)
            if entry is not None and entry.get("continuation_verified") is True:
                return True
        return False

    @staticmethod
    def _choose_ledger_entry(current: dict, candidate: dict,
                             base: dict | None) -> dict:
        """Conflict rule for one attempt both sides changed: a
        durable receipt (confirmed/uncertain) is never overwritten
        by weaker evidence (dispatched/refused); stronger candidate
        evidence wins; equal ranks merge field-wise from base."""
        ranks = {"dispatched": 0, "refused": 1, "uncertain": 2, "confirmed": 3}
        cur_rank = ranks.get(current.get("state"), 0)
        cand_rank = ranks.get(candidate.get("state"), 0)
        if cand_rank > cur_rank:
            return copy.deepcopy(candidate)
        if cur_rank > cand_rank:
            return copy.deepcopy(current)
        merged = copy.deepcopy(current)
        if isinstance(base, dict):
            for field_name, value in candidate.items():
                if (base.get(field_name) != value
                        and current.get(field_name) == base.get(field_name)):
                    merged[field_name] = copy.deepcopy(value)
        evidence = {"": 0, "dispatching": 0, "clicked": 1, "ack_lost": 2,
                    "clicked_stopped_during_flight": 3}
        if (evidence.get(candidate.get("dispatch_evidence"), 0)
                > evidence.get(current.get("dispatch_evidence"), 0)):
            merged["dispatch_evidence"] = candidate.get("dispatch_evidence")
        return merged

    @staticmethod
    def _choose_batch(batch_current: dict, batch_candidate: dict) -> dict:
        """Conflict rule for one batch both sides changed: terminal
        receipts (confirmed/uncertain) outrank active work; equal
        ranks keep the current row with max confirmed progress."""
        ranks = {"active": 0, "refused": 1, "stopped": 2,
                 "uncertain": 3, "confirmed": 4}
        cur_rank = ranks.get(batch_current.get("state"), 0)
        cand_rank = ranks.get(batch_candidate.get("state"), 0)
        if cand_rank > cur_rank:
            return copy.deepcopy(batch_candidate)
        if cand_rank < cur_rank:
            return copy.deepcopy(batch_current)
        merged = copy.deepcopy(batch_current)
        cand_parts = batch_candidate.get("parts_confirmed")
        cur_parts = batch_current.get("parts_confirmed")
        if type(cand_parts) is int and type(cur_parts) is int:
            merged["parts_confirmed"] = max(cur_parts, cand_parts)
        return merged

    def _merge_mapping(self, current: dict, base: dict, candidate: dict,
                       *, kind: str | None = None,
                       allow_deletions: bool = True) -> dict:
        """Apply candidate-vs-base changes onto the current mapping.

        Keys the candidate did not touch keep their current
        (possibly concurrently-updated) values; keys both sides
        changed resolve via the durable-evidence choosers; keys
        the candidate deleted are removed only if the current
        value is still the untouched base value.
        """
        merged = copy.deepcopy(current)
        for key, base_value in base.items():
            if (allow_deletions and key not in candidate
                    and key in merged and merged[key] == base_value):
                del merged[key]
        missing = object()
        for key, cand_value in candidate.items():
            if key in base and base[key] == cand_value:
                continue  # untouched by candidate: current wins
            if key not in merged:
                merged[key] = copy.deepcopy(cand_value)
                continue
            cur_value = merged[key]
            if cur_value == cand_value or cur_value == base.get(key, missing):
                merged[key] = copy.deepcopy(cand_value)
                continue
            if kind == "ledger" and isinstance(cur_value, dict) \
                    and isinstance(cand_value, dict):
                merged[key] = self._choose_ledger_entry(
                    cur_value, cand_value, base.get(key)
                    if isinstance(base.get(key), dict) else None)
            elif kind == "batch" and isinstance(cur_value, dict) \
                    and isinstance(cand_value, dict):
                merged[key] = self._choose_batch(cur_value, cand_value)
            # else: concurrent authoritative value preserved
        return merged

    @staticmethod
    def _appended_audit_rows(base_audit: list, candidate_audit: list) -> list:
        """Rows appended to base to produce candidate (ring-trimmed)."""
        if candidate_audit == base_audit:
            return []
        for count in range(len(candidate_audit) + 1):
            appended = candidate_audit[len(candidate_audit) - count:] if count else []
            if (base_audit + appended)[-AUDIT_RING:] == candidate_audit:
                return list(appended)
        return []

    def _save(self, state: dict) -> None:
        """Atomically merge this snapshot's changes into stored state.

        The whole read/merge/write runs under `_state_lock`, and only
        the candidate's diff against its load-time base is applied
        onto the current stored state:

        * stops are monotonic — current, candidate-added, and
          locally-latched stops all survive (a stale save can never
          resurrect a session a concurrent stop just latched,
          even if the latch landed while the storage write was
          paused mid-flight: the local latch is re-checked after
          the write, still under the lock);
        * bindings/batches/ledger/long-evidence merge per key with
          durable receipts never downgraded by stale evidence;
        * audit rows appended on this snapshot are appended to the
          current audit (no concurrent row is lost or duplicated).
        """
        if not isinstance(state, dict):
            raise TypeError("transport state must be a dict")
        snapshot = state if isinstance(state, _StateSnapshot) else None
        candidate = self._normalize_state(dict(state))
        tracked_base = getattr(snapshot, "_base", None) if snapshot else None
        base = (self._normalize_state(tracked_base)
                if isinstance(tracked_base, dict) else None)
        pending_audit = (
            [copy.deepcopy(row)
             for row in (getattr(snapshot, "_pending_audit_rows", None) or [])]
            if snapshot is not None else None)
        allow_deletions = base is not None
        transaction = getattr(self._storage, "transaction", None)
        with self._state_lock, (transaction() if callable(transaction) else nullcontext()):
            while True:
                current = self._normalize_state(self._storage.get("state"))
                effective_base = current if base is None else base
                merged = copy.deepcopy(current)
                stopped = dict(current["stopped"])
                for session_id, reason in candidate["stopped"].items():
                    if session_id not in effective_base["stopped"]:
                        stopped.setdefault(session_id, reason)
                for session_id, reason in self._local_stopped_snapshot().items():
                    stopped.setdefault(session_id, reason)
                merged["stopped"] = stopped
                merged["bindings"] = self._merge_mapping(
                    current["bindings"], effective_base["bindings"],
                    candidate["bindings"], allow_deletions=allow_deletions)
                merged["batches"] = self._merge_mapping(
                    current["batches"], effective_base["batches"],
                    candidate["batches"], kind="batch",
                    allow_deletions=allow_deletions)
                merged["ledger"] = self._merge_mapping(
                    current["ledger"], effective_base["ledger"],
                    candidate["ledger"], kind="ledger",
                    allow_deletions=allow_deletions)
                merged["long_evidence"] = self._merge_mapping(
                    current["long_evidence"], effective_base["long_evidence"],
                    candidate["long_evidence"],
                    allow_deletions=allow_deletions)
                merged["fanouts"] = self._merge_mapping(
                    current["fanouts"], effective_base["fanouts"],
                    candidate["fanouts"], allow_deletions=False)
                merged["fanout_reviews"] = self._merge_mapping(
                    current["fanout_reviews"], effective_base["fanout_reviews"],
                    candidate["fanout_reviews"], allow_deletions=False)
                merged["archived_fanouts"] = self._merge_mapping(
                    current["archived_fanouts"], effective_base["archived_fanouts"],
                    candidate["archived_fanouts"], allow_deletions=False)
                # A stale pre-archive snapshot may never resurrect an
                # archived record or overwrite its immutable history.
                for fanout_id in merged["archived_fanouts"]:
                    merged["fanouts"].pop(fanout_id, None)
                    merged["fanout_reviews"].pop(fanout_id, None)
                if pending_audit is None:
                    pending_audit = self._appended_audit_rows(
                        effective_base["audit"], candidate["audit"])
                merged["audit"] = (
                    current["audit"] + pending_audit)[-AUDIT_RING:]
                self._storage.set("state", merged)
                if snapshot is not None:
                    snapshot._base = copy.deepcopy(merged)
                    snapshot._pending_audit_rows = []
                base = merged
                pending_audit = []
                # A latch that landed while the write above was in
                # flight (e.g. paused storage) is persisted before
                # the lock is released, so no later save can win.
                local = self._local_stopped_snapshot()
                if all(sid in merged["stopped"] for sid in local):
                    break

    def _audit(self, state: dict, event: str, **fields) -> None:
        row = {"event": event, "ts": int(self._clock.now())}
        row.update(fields)
        state["audit"] = (state["audit"] + [row])[-AUDIT_RING:]
        pending = getattr(state, "_pending_audit_rows", None)
        if isinstance(pending, list):
            pending.append(copy.deepcopy(row))

    def audit_log(self) -> list[dict]:
        return list(self._load()["audit"])

    # -- visible status ----------------------------------------------------------

    def status(self, session_id: str) -> dict:
        state = self._load()
        owned = [
            b for b in state["bindings"].values() if b["session_id"] == session_id
        ]
        owned.sort(key=lambda b: b["tab_id"])
        active = [b for b in owned if self._clock.now() <= b["expires_at"]]
        if session_id in state["stopped"]:
            visible, reason = "STOPPED", state["stopped"][session_id]
        elif not owned:
            visible, reason = "UNBOUND", "no_binding"
        elif not active:
            visible, reason = "EXPIRED", "session_expired"
        else:
            visible, reason = "ARMED", "ok"
        attempts = [
            a for a in state["ledger"].values() if a["session_id"] == session_id
        ]
        first = (active or owned or [None])[0]
        return {
            "session_id": session_id,
            "state": visible,
            "reason": reason,
            "tab_id": first["tab_id"] if first else None,
            "origin": first["origin"] if first else None,
            "conversation_key": first["conversation_key"] if first else None,
            "binding_count": len(owned),
            "bindings": [
                {
                    "tab_id": b["tab_id"],
                    "origin": b["origin"],
                    "conversation_key": b["conversation_key"],
                    # Durable identity (tab_id alone is only a lookup
                    # hint): coordinators revalidate these against the
                    # trusted binding when present. Window/profile are
                    # surfaced as None while no host can establish them
                    # (Browser MCP tab descriptors carry no window id);
                    # the keys keep the row schema forward-compatible.
                    "binding_id": b.get("binding_id"),
                    "page_instance_id": b.get("page_instance_id"),
                    "window_id": b.get("window_id"),
                    "profile_id": b.get("profile_id"),
                }
                for b in owned
            ],
            "attempts": {
                s: sum(1 for a in attempts if a["state"] == s)
                for s in ("confirmed", "refused", "uncertain", "dispatched")
            },
        }

    def batch_status(self, attempt_id: str) -> dict:
        """Protocol-level completion: complete only when `confirmed`."""
        state = self._load()
        batch = state["batches"].get(attempt_id)
        if batch is None:
            return {
                "known": False,
                "attempt_id": attempt_id,
                "state": "unknown",
                "complete": False,
                "parts_confirmed": 0,
                "parts_total": 0,
            }
        # A batch receipt cannot be stronger than its individual receipts.
        # This also masks any interrupted provisional receipt on restart.
        batch = copy.deepcopy(batch)
        if batch["state"] == "confirmed":
            self._refresh_batch(state, batch)
        return {
            "known": True,
            "attempt_id": attempt_id,
            "state": batch["state"],
            "complete": batch["state"] == "confirmed",
            "parts_confirmed": batch["parts_confirmed"],
            "parts_total": batch["parts_total"],
            "session_id": batch["session_id"],
        }

    def reserve_fanout(self, session_id: str, source_binding_id: str,
                       source_node_id: int, message_hash: str, text_digest: str,
                       destinations: tuple[tuple[str, str], ...]) -> None:
        """Write immutable privacy-safe fan-out intent before any destination send.

        Durable receipt states remain authoritative; this record preserves the
        routes and proposal identities even if the coordinator dies between
        destinations. It never stores message text or authorizes a send.
        """
        import re

        if (type(session_id) is not str or not session_id or
                type(source_binding_id) is not str or not source_binding_id or
                type(source_node_id) is not int or source_node_id <= 0 or
                type(message_hash) is not str or
                re.fullmatch(r"[0-9a-f]{64}", message_hash) is None or
                type(text_digest) is not str or
                re.fullmatch(r"[0-9a-f]{64}", text_digest) is None or
                type(destinations) is not tuple or not 1 <= len(destinations) <= 4096):
            raise ValueError("invalid fanout metadata")
        state = self._load()
        if session_id in state["stopped"]:
            raise HostError("session_stopped")
        source = state["bindings"].get(source_binding_id)
        if not isinstance(source, dict) or source.get("session_id") != session_id:
            raise ValueError("unknown fanout source")
        targets = []
        for pair in destinations:
            if type(pair) is not tuple or len(pair) != 2:
                raise ValueError("invalid fanout destination")
            binding_id, attempt_id = pair
            if type(binding_id) is not str or not binding_id or binding_id == source_binding_id:
                raise ValueError("invalid fanout destination")
            check_attempt_id(attempt_id)
            target = state["bindings"].get(binding_id)
            if not isinstance(target, dict) or target.get("session_id") != session_id:
                raise ValueError("unknown fanout destination")
            targets.append({"binding_id": binding_id, "attempt_id": attempt_id,
                            "origin": target.get("origin"),
                            "conversation_key": target.get("conversation_key")})
        if len({x["binding_id"] for x in targets}) != len(targets) or len(
                {x["attempt_id"] for x in targets}) != len(targets):
            raise ValueError("duplicate fanout destination or attempt")
        record_id = targets[0]["attempt_id"]
        if record_id in state["archived_fanouts"]:
            raise ValueError("fanout identity already archived")
        record = {"session_id": session_id, "source_binding_id": source_binding_id,
                  "source_origin": source.get("origin"),
                  "source_conversation_key": source.get("conversation_key"),
                  "source_node_id": source_node_id, "message_id_sha256": message_hash,
                  "text_sha256": text_digest, "destinations": targets}
        previous = state["fanouts"].get(record_id)
        if previous is not None:
            if previous != record:
                raise ValueError("fanout identity collision")
            return
        if len(state["fanouts"]) >= 10000:
            raise HostError("fanout_inventory_full")
        state["fanouts"][record_id] = record
        self._audit(state, "fanout_reserved", session_id=session_id,
                    attempt_id=record_id, destinations=len(targets))
        self._save(state)
        if self._load()["fanouts"].get(record_id) != record:
            raise HostError("fanout_reservation_unverified")

    def _fanout_complete(self, state: dict, record: dict) -> bool:
        for target in record["destinations"]:
            batch = state["batches"].get(target["attempt_id"])
            if (not isinstance(batch, dict) or batch.get("state") != "confirmed"
                    or batch.get("session_id") != record["session_id"]
                    or batch.get("binding_id") != target["binding_id"]
                    or batch.get("text_hash") != record["text_sha256"]):
                return False
            batch = copy.deepcopy(batch)
            self._refresh_batch(state, batch)
            if batch["state"] != "confirmed":
                return False
        return True

    def unreviewed_fanouts(self) -> list[str]:
        """Identify incomplete historical fan-outs, without authorizing retries."""
        state = self._load()
        return [record_id for record_id, record in state["fanouts"].items()
                if record_id not in state["fanout_reviews"]
                and not self._fanout_complete(state, record)]

    @_exclusive_frozen_admin
    @_exclusive_delivery(recovery=True)
    def review_fanout(self, session_id: str, fanout_id: str) -> None:
        """Record explicit owner review of a frozen fan-out, not delivery proof."""
        check_attempt_id(fanout_id)
        state = self._load()
        record = state["fanouts"].get(fanout_id)
        if not isinstance(record, dict) or record.get("session_id") != session_id:
            raise ValueError("fanout not found")
        if session_id not in state["stopped"]:
            raise HostError("session_not_frozen")
        if (any(entry.get("session_id") == session_id and
                (entry.get("state") == "dispatched" or entry.get("receipt_pending") is True)
                for entry in state["ledger"].values())
                or any(batch.get("session_id") == session_id and batch.get("state") == "active"
                       for batch in state["batches"].values())):
            raise HostError("recovery_required")
        if fanout_id in state["fanout_reviews"]:
            return
        state["fanout_reviews"][fanout_id] = {"session_id": session_id, "owner_reviewed": True}
        self._audit(state, "fanout_owner_reviewed", session_id=session_id,
                    attempt_id=fanout_id)
        self._save(state)
        if self._load()["fanout_reviews"].get(fanout_id) != {
                "session_id": session_id, "owner_reviewed": True}:
            raise HostError("review_write_unverified")

    @_exclusive_frozen_admin
    @_exclusive_delivery(recovery=True)
    def archive_fanout(self, session_id: str, fanout_id: str) -> None:
        """Atomically archive one frozen, explicitly reviewed fan-out.

        Archive history remains in the owner-private SQLite database. A
        monotonic tombstone prevents stale snapshots from resurrecting it.
        Delivery ledgers and batches are never removed or weakened.
        """
        check_attempt_id(fanout_id)
        archive = getattr(self._storage, "archive_fanout", None)
        transaction = getattr(self._storage, "transaction", None)
        if not callable(archive) or not callable(transaction):
            raise HostError("durable_archive_unavailable")
        with self._state_lock, transaction():
            state = self._load()
            record = state["fanouts"].get(fanout_id)
            if not isinstance(record, dict) or record.get("session_id") != session_id:
                raise ValueError("fanout not found")
            if session_id not in state["stopped"]:
                raise HostError("session_not_frozen")
            if (any(entry.get("session_id") == session_id and
                    (entry.get("state") == "dispatched" or entry.get("receipt_pending") is True)
                    for entry in state["ledger"].values())
                    or any(batch.get("session_id") == session_id and batch.get("state") == "active"
                           for batch in state["batches"].values())):
                raise HostError("recovery_required")
            reviewed = state["fanout_reviews"].get(fanout_id)
            complete = self._fanout_complete(state, record)
            # Even currently confirmed receipts can be revised by later
            # evidence. Require a deliberate owner review before moving a
            # record outside the active, rechecked inventory.
            if reviewed is None:
                raise HostError("owner_review_required")
            payload = {"record": record, "review": reviewed,
                       "all_confirmed_at_archive": complete}
            archive(fanout_id, session_id, payload)
            state["archived_fanouts"][fanout_id] = {"session_id": session_id}
            del state["fanouts"][fanout_id]
            state["fanout_reviews"].pop(fanout_id, None)
            self._audit(state, "fanout_archived", session_id=session_id, attempt_id=fanout_id)
            self._storage.set("state", dict(state))

    def recovery_inventory(self, session_id: str | None = None, *,
                           fanout_offset: int = 0, batch_offset: int = 0,
                           fanout_id: str | None = None,
                           destination_offset: int = 0, limit: int = 20,
                           archived: bool = False) -> dict:
        """Return a bounded content-free snapshot without page access.

        Independent offsets page the fan-out and batch lists; destination
        paging requires selecting one fan-out. Counts and offsets are snapshot
        hints, not stable cursors across concurrent changes.
        """
        if session_id is not None and (type(session_id) is not str or not session_id):
            raise ValueError("invalid session_id")
        if fanout_id is not None:
            check_attempt_id(fanout_id)
        if (any(type(value) is not int or value < 0 for value in
                (fanout_offset, batch_offset, destination_offset))
                or type(limit) is not int or not 1 <= limit <= 20
                or type(archived) is not bool
                or (destination_offset and fanout_id is None)):
            raise ValueError("invalid recovery pagination")
        state = self._load()
        archived_reviews = {}
        if archived:
            list_archive = getattr(self._storage, "archived_fanouts", None)
            if not callable(list_archive):
                raise HostError("durable_archive_unavailable")
            archive_rows, fanouts_total = list_archive(session_id, fanout_id, fanout_offset, limit)
            fanout_entries = []
            for key, payload in archive_rows:
                fanout_entries.append((key, payload["record"]))
                archived_reviews[key] = payload.get("review") is not None
        else:
            all_fanouts = [(key, value) for key, value in state["fanouts"].items()
                           if (session_id is None or value.get("session_id") == session_id)
                           and (fanout_id is None or key == fanout_id)]
            fanouts_total = len(all_fanouts)
            fanout_entries = all_fanouts[fanout_offset:fanout_offset + limit]
        batch_entries = [(key, value) for key, value in state["batches"].items()
                         if session_id is None or value.get("session_id") == session_id]
        result = []
        for record_id, record in fanout_entries:
            source = state["bindings"].get(record["source_binding_id"], {})
            row = {"fanout_id": record_id, "session_id": record["session_id"],
                   "source_binding_id": record["source_binding_id"],
                   "source_origin": record.get("source_origin", source.get("origin")),
                   "source_conversation_key": record.get("source_conversation_key", source.get("conversation_key")),
                   "source_node_id": record["source_node_id"],
                   "message_id_sha256": record["message_id_sha256"],
                   "text_sha256": record["text_sha256"],
                   "owner_reviewed": (archived_reviews.get(record_id, False) if archived
                                      else record_id in state["fanout_reviews"]),
                   "archived": archived,
                   "all_confirmed": self._fanout_complete(state, record),
                   "destinations": [], "destinations_total": len(record["destinations"]),
                   "destinations_offset": destination_offset,
                   "destinations_next_offset": (
                       destination_offset + limit if destination_offset + limit < len(record["destinations"])
                       else None)}
            for target in record["destinations"][destination_offset:destination_offset + limit]:
                attempt_id = target["attempt_id"]
                batch = copy.deepcopy(state["batches"].get(attempt_id))
                if batch is None:
                    status, confirmed, total = "not_recorded", 0, None
                elif (batch.get("session_id") != record["session_id"]
                      or batch.get("binding_id") != target["binding_id"]
                      or batch.get("text_hash") != record["text_sha256"]):
                    status, confirmed, total = "identity_mismatch", 0, None
                else:
                    # Never promote an uncertain/stopped batch merely
                    # because some part receipts are confirmed.
                    if batch["state"] == "confirmed":
                        self._refresh_batch(state, batch)
                    status = batch["state"]
                    confirmed, total = batch["parts_confirmed"], batch["parts_total"]
                dest = state["bindings"].get(target["binding_id"], {})
                row["destinations"].append({
                    "binding_id": target["binding_id"],
                    "origin": target.get("origin", dest.get("origin")),
                    "conversation_key": target.get("conversation_key", dest.get("conversation_key")),
                    "attempt_id": attempt_id, "state": status,
                    "parts_confirmed": confirmed, "parts_total": total,
                })
            result.append(row)
        batches = []
        for attempt_id, original in batch_entries[batch_offset:batch_offset + limit]:
            batch = copy.deepcopy(original)
            if batch["state"] == "confirmed":
                self._refresh_batch(state, batch)
            dest = state["bindings"].get(batch["binding_id"], {})
            batches.append({"attempt_id": attempt_id,
                            "session_id": batch["session_id"],
                            "binding_id": batch["binding_id"],
                            "conversation_key": dest.get("conversation_key"),
                            "state": batch["state"],
                            "parts_confirmed": batch["parts_confirmed"],
                            "parts_total": batch["parts_total"]})
        return {"fanouts": result, "batches": batches, "snapshot_only": True,
                "fanouts_total": fanouts_total, "batches_total": len(batch_entries),
                "fanouts_next_offset": (fanout_offset + limit
                                        if fanout_offset + limit < fanouts_total else None),
                "batches_next_offset": (batch_offset + limit
                                        if batch_offset + limit < len(batch_entries) else None),
                "automatic_retry_safe": False}

    # -- tab management passthroughs (Browser MCP hosts) ----------------------
    #
    # Additive capability surface (see TabManagingHost): multiple
    # existing tabs, opening new tabs, owner-designated working
    # window. Hosts without the capability (the extension fallback)
    # fail closed with tab_management_unavailable; nothing here
    # changes designate/read/send semantics for either host.

    def _tab_capability(self, name: str):
        fn = getattr(self._host, name, None)
        if not callable(fn):
            raise HostError("tab_management_unavailable")
        return fn

    def list_tabs(self, session_id: str):
        """Content-free enumeration of accessible tabs (no message
        content; discovery never designates). Session-scoped: a
        stopped session refuses ``session_stopped``; O's coordinator
        treats any refusal as clean unavailability and keeps its
        session untouched. (Required positional: callers probing the
        signature for a session argument must find one.)"""
        if type(session_id) is not str or not session_id:
            raise HostError("invalid_session")
        if session_id in self._load()["stopped"]:
            raise HostError("session_stopped")
        return self._tab_capability("list_tabs")()

    def discover_tabs(self, session_id: str):
        return self.list_tabs(session_id)

    def release_binding(self, binding: TabBinding) -> None:
        """Drop one binding from transport state (tab itself stays
        open). Owner-explicit participant removal only: the binding
        must match the trusted stored binding exactly."""
        self._release_stored(binding)

    def close_tab(self, binding: TabBinding) -> None:
        """Close the binding's tab via the host (engine-enforced:
        only session-opened tabs close), then drop the binding.
        Capability or host refusal leaves transport state untouched."""
        close = self._tab_capability("close_tab")
        tab_id = getattr(binding, "tab_id", None)
        if type(tab_id) is not int or tab_id < 0:
            raise HostError("invalid_binding")
        close(tab_id)
        self._release_stored(binding)

    def _release_stored(self, binding: TabBinding) -> None:
        binding_id = getattr(binding, "binding_id", None)
        if type(binding_id) is not str or not binding_id:
            raise HostError("invalid_binding")
        state = self._load()
        stored = state["bindings"].get(binding_id)
        if stored is None:
            raise HostError("binding_unknown")
        if (
            stored["tab_id"] != getattr(binding, "tab_id", None)
            or stored["session_id"] != getattr(binding, "session_id", None)
            or stored["conversation_key"]
            != getattr(binding, "conversation_key", None)
        ):
            raise HostError("binding_mismatch")
        del state["bindings"][binding_id]
        self._audit(
            state,
            "release_binding",
            session_id=stored["session_id"],
            tab_id=stored["tab_id"],
        )
        self._save(state)

    def list_browsers(self):
        return self._tab_capability("list_browsers")()

    def open_tab(self, url: str | None = None, *, browser: str | None = None):
        return self._tab_capability("open_tab")(url, browser=browser)

    def select_tab(self, tab_id: int) -> None:
        self._tab_capability("select_tab")(tab_id)

    def designate_window(self, window_id: int | None) -> None:
        self._tab_capability("designate_window")(window_id)

    @property
    def designated_window(self) -> int | None:
        value = getattr(self._host, "designated_window", None)
        return value if type(value) is int else None

    # -- stop latch ---------------------------------------------------------------

    def stop(self, session_id: str, reason: str = "owner_stop") -> None:
        check_reason(reason)
        # Local latch first: visible to every thread immediately,
        # even if the durable write or host notification below
        # blocks (fallback channel locked by an in-flight request).
        self.latch_stop(session_id, reason)
        state = self._load()
        state["stopped"][session_id] = reason
        self._audit(state, "stop", session_id=session_id, reason=reason)
        self._save(state)
        notify = getattr(self._host, "stop_session", None)
        if callable(notify):
            try:
                notify(session_id)
            except (HostError, OSError):
                pass  # local latch already set; host sync is best-effort

    def _stop_locked(self, state: dict, session_id: str, reason: str) -> None:
        if session_id not in state["stopped"]:
            state["stopped"][session_id] = reason
            self._audit(state, "stop", session_id=session_id, reason=reason)
        self.latch_stop(session_id, reason)

    # -- binding validation (before EVERY operation) ------------------------------

    def _validate(self, state: dict, binding: TabBinding) -> str | None:
        """None if live, else the stop reason. Every presented field —
        including expiry — must equal the trusted stored binding, and
        expiry is enforced from the STORED value."""
        stored = state["bindings"].get(binding.binding_id)
        if (
            stored is None
            or stored["session_id"] != binding.session_id
            or stored["tab_id"] != binding.tab_id
            or stored["origin"] != binding.origin
            or stored["conversation_key"] != binding.conversation_key
            or stored["page_instance_id"] != binding.page_instance_id
            or stored["expires_at"] != binding.expires_at
        ):
            return "wrong_tab" if stored is not None else "binding_unknown"
        if binding.session_id in state["stopped"]:
            return state["stopped"][binding.session_id]
        if self._clock.now() > stored["expires_at"]:
            return "session_expired"
        try:
            origin = self._host.tab_origin(binding.tab_id)
        except HostError as exc:
            return exc.reason
        if origin is None:
            # URL not visible for this tab (e.g. navigated away without
            # the broad `tabs` permission): fail closed, never guess.
            return "origin_unverifiable"
        if origin != binding.origin:
            return "origin_mismatch"
        try:
            probe = self._host.probe(binding.tab_id)
        except HostError as exc:
            return exc.reason
        if probe.get("origin") != binding.origin:
            return "origin_mismatch"
        if probe.get("conversationKey") != binding.conversation_key:
            return "conversation_mismatch"
        if probe.get("pageInstanceId") != binding.page_instance_id:
            return "stale_page"
        if probe.get("loginWall"):
            return "login_wall"
        fresh = self._load()
        if binding.session_id in fresh["stopped"]:
            return fresh["stopped"][binding.session_id]
        return None

    def _fail(self, state: dict, binding: TabBinding, problem: str) -> None:
        self._stop_locked(state, binding.session_id, problem)
        self._save(state)

    # -- designate ------------------------------------------------------------------

    def designate(
        self,
        session_id: str,
        tab_id: int,
        *,
        expected_origin: str,
        expected_conversation_key: str,
        ttl_seconds: float,
    ) -> BindOutcome:
        ttl = check_seconds(ttl_seconds, name="ttl_seconds", maximum=MAX_TTL_SECONDS)
        if not valid_conversation_key(expected_conversation_key):
            return BindOutcome(False, None, "conversation_key_invalid")
        state = self._load()
        if session_id in state["stopped"]:
            return BindOutcome(False, None, "session_stopped")
        for existing in state["bindings"].values():
            if (
                existing["session_id"] == session_id
                and existing["conversation_key"] == expected_conversation_key
                and self._clock.now() <= existing["expires_at"]
            ):
                return BindOutcome(False, None, "binding_exists")
        try:
            probe = self._host.probe(tab_id)
        except HostError as exc:
            return BindOutcome(False, None, exc.reason)
        if probe.get("origin") != expected_origin:
            return BindOutcome(False, None, "origin_mismatch")
        if probe.get("conversationKey") != expected_conversation_key:
            return BindOutcome(False, None, "conversation_mismatch")
        if probe.get("loginWall"):
            return BindOutcome(False, None, "login_wall")
        if not probe.get("composerPresent") or not probe.get("sendPresent"):
            return BindOutcome(False, None, "composer_missing")
        binding = TabBinding(
            binding_id=uuid.uuid4().hex,
            session_id=session_id,
            tab_id=tab_id,
            origin=probe["origin"],
            conversation_key=probe["conversationKey"],
            page_instance_id=probe["pageInstanceId"],
            expires_at=self._clock.now() + ttl,
        )
        register = getattr(self._host, "register_binding", None)
        if callable(register):
            try:
                register(
                    {
                        "bindingId": binding.binding_id,
                        "sessionId": binding.session_id,
                        "tabId": binding.tab_id,
                        "origin": binding.origin,
                        "conversationKey": binding.conversation_key,
                        "pageInstanceId": binding.page_instance_id,
                        "expiresAt": binding.expires_at,
                    }
                )
            except HostError as exc:
                return BindOutcome(False, None, exc.reason)
        state = self._load()
        state["bindings"][binding.binding_id] = asdict(binding)
        self._audit(
            state,
            "bind",
            session_id=session_id,
            tab_id=tab_id,
            origin=binding.origin,
            conversation_key=binding.conversation_key,
        )
        self._save(state)
        return BindOutcome(True, binding, "ok")

    # -- read -------------------------------------------------------------------------

    def _host_read(self, binding: TabBinding, after: int, limit: int) -> list[dict]:
        fn = getattr(self._host, "read_for_binding", None)
        if callable(fn):
            return fn(binding.binding_id, after, limit)
        return self._host.read_messages(binding.tab_id, after, limit)

    def _host_compose(
        self, binding: TabBinding, text: str, attempt_id: str, identity: dict
    ) -> dict:
        fn = getattr(self._host, "send_for_binding", None)
        if callable(fn):
            return fn(binding.binding_id, text, attempt_id)
        return self._host.compose_and_send(binding.tab_id, text, attempt_id, identity)

    def _sent_node_ids(self, state: dict, binding: TabBinding) -> set[int]:
        return {
            a["node_id"]
            for a in state["ledger"].values()
            if a["binding_id"] == binding.binding_id
            and a["state"] == "confirmed"
            and a["node_id"] is not None
        }

    def _drain_host_events(self, session_id: str) -> None:
        """Adopt worker-originated stops (e.g. popup STOP) promptly.

        Best-effort: the worker re-validates its latch on every op, so a
        failed drain never weakens safety - it only delays this local
        mirror. Hosts without poll support are skipped.
        """
        fn = getattr(self._host, "poll_events", None)
        if not callable(fn):
            return
        try:
            events = fn()
        except HostError:
            return
        if not isinstance(events, list) or not events:
            return
        state = self._load()
        changed = False
        for event in events:
            if not isinstance(event, dict):
                continue
            if (
                event.get("event") == "session_stopped"
                and event.get("sessionId") == session_id
                and session_id not in state["stopped"]
            ):
                reason = event.get("reason") or "owner_stop"
                state["stopped"][session_id] = reason
                self.latch_stop(session_id, reason)
                self._audit(state, "stop", session_id=session_id, reason=reason)
                changed = True
        if changed:
            self._save(state)

    def read(self, binding: TabBinding, after_node_id: int = 0) -> ReadOutcome:
        self._drain_host_events(binding.session_id)
        state = self._load()
        problem = self._validate(state, binding)
        if problem is not None:
            self._fail(state, binding, problem)
            return ReadOutcome(False, (), after_node_id, problem)
        try:
            rows = self._host_read(binding, after_node_id, MAX_READ_BATCH)
        except HostError as exc:
            state = self._load()
            self._fail(state, binding, exc.reason)
            return ReadOutcome(False, (), after_node_id, exc.reason)
        sent_nodes = self._sent_node_ids(self._load(), binding)
        enriched = []
        previous_id = after_node_id
        for row in rows:
            raw_id = row.get("nodeId") if isinstance(row, dict) else None
            if type(raw_id) is not int or raw_id <= previous_id:
                # Cursor/order evidence is broken; never emit rows a
                # coordinator could misread as a monotonic stream.
                state = self._load()
                self._fail(state, binding, "read_order_invalid")
                return ReadOutcome(
                    False, (), after_node_id, "read_order_invalid"
                )
            previous_id = raw_id
            node_id = raw_id
            relay_echo = node_id in sent_nodes
            # Normalize the adapter's internal role vocabulary to the
            # canonical bundle-v1 public schema at this boundary.
            adapter_role = row.get("role")
            if adapter_role == "assistant":
                speaker: str | None = "assistant"
                speaker_verified = row.get("roleVerified") is True
            elif adapter_role == "own":
                speaker = "owner"
                speaker_verified = row.get("roleVerified") is True
            else:
                speaker = None
                speaker_verified = False
            if relay_echo:
                # Ledger-confirmed node: we dispatched it, so own-ness is
                # proven unless the page positively attributes the node
                # to the assistant (contradictory evidence -> unverified).
                speaker = "owner"
                speaker_verified = adapter_role != "assistant"
            adapter_message_id = row.get("messageId")
            identity_stable = bool(
                row.get("identityStable") is True
                and isinstance(adapter_message_id, str)
                and adapter_message_id
            )
            page_streaming = row.get("pageStreaming")
            if row.get("complete") is True and page_streaming is False:
                completion_state = "complete"
            elif page_streaming is True or row.get("completionState") == "streaming":
                completion_state = "streaming"
            else:
                completion_state = "unknown"
            complete = completion_state == "complete"
            # metadata_verified bundles every provenance check the
            # coordinator requires: speaker attribution positively
            # verified, stable identity present, and completion
            # evidence determinate. Unknown completion therefore fails
            # closed (metadata unverified -> coordinator pauses) while
            # known-streaming rows wait. Positive completion evidence
            # and stable identity are never weakened.
            metadata_verified = bool(
                speaker_verified
                and identity_stable
                and completion_state != "unknown"
            )
            raw_text = row.get("text")
            text_value = raw_text if isinstance(raw_text, str) else ""
            # Truncated evidence is computed here too (code points):
            # an over-cap row can never confirm a send or be relayed
            # as complete content, whatever the adapter claimed.
            truncated = bool(row.get("truncated")) or len(text_value) > MAX_MESSAGE_CHARS
            enriched.append(
                {
                    "node_id": node_id,
                    "message_id": adapter_message_id if identity_stable else None,
                    "text": text_value,
                    "speaker": speaker,
                    "metadata_verified": metadata_verified,
                    "identity_stable": identity_stable,
                    "complete": complete,
                    "completion_state": completion_state,
                    "state": "ready" if complete else "streaming",
                    "truncated": truncated,
                    "relay_echo": relay_echo,
                }
            )
        cursor = enriched[-1]["node_id"] if enriched else after_node_id
        state = self._load()
        self._audit(
            state, "read", session_id=binding.session_id, count=len(rows), cursor=cursor
        )
        self._save(state)
        return ReadOutcome(True, tuple(enriched), cursor, "ok")

    # -- readback scan / evaluation ----------------------------------------------------

    def _scan_candidates(
        self, binding: TabBinding, after: int, text_hash: str
    ) -> tuple[list[int], bool, str]:
        """Post-cursor candidates; complete=False on ANY incompleteness.

        An incomplete scan never confirms: page failure, a truncated
        candidate row, or exhausting the page cap without reaching
        the end of newly-arrived rows all take precedence over
        candidate evidence collected so far (later pages could hold
        ambiguous duplicates the scan never saw).
        """
        found: list[int] = []
        cursor = after
        for _ in range(20):
            outcome = self.read(binding, cursor)
            if not outcome.ok:
                return found, False, outcome.reason
            for row in outcome.messages:
                # Uninspectable relevant rows TAINT the whole scan
                # (incomplete, never skipped): a truncated own-side or
                # unknown-side row might BE the dispatch or a duplicate
                # of it — clipped text can neither confirm nor clear.
                own_side = row["relay_echo"] or row["speaker"] in ("owner", "user")
                unknown_side = row["speaker"] is None and not row["relay_echo"]
                if row["truncated"] and (own_side or unknown_side):
                    return found, False, "scan_truncated_row"
                if _hash(row["text"]) != text_hash:
                    continue
                # A hash-matching row must be FULLY inspectable to count
                # as our candidate or be dismissed as the other side's.
                # Unknown role, unstable identity, unknown/streaming
                # completion, or unverified metadata on a matching row
                # makes the scan incomplete (poll sees it again; at the
                # deadline the attempt lands UNCERTAIN, never CONFIRMED).
                verified_assistant = (
                    row["speaker"] == "assistant"
                    and row["metadata_verified"]
                    and row["identity_stable"]
                    and row["completion_state"] == "complete"
                    and not row["truncated"]
                )
                if verified_assistant:
                    continue
                if (
                    own_side
                    and row["identity_stable"]
                    and row["completion_state"] == "complete"
                    and row["metadata_verified"]
                ):
                    found.append(row["node_id"])
                    continue
                return found, False, "scan_unverified_candidate"
            if not outcome.messages or outcome.next_cursor == cursor:
                return found, True, "ok"
            cursor = outcome.next_cursor
        # Page cap exhausted with more rows possibly beyond: the scan
        # is INCOMPLETE, never complete.
        return found, False, "scan_incomplete"

    def _evaluate_readback(
        self, binding: TabBinding, attempt_id: str, confirm_reason: str = "readback_found"
    ) -> SendOutcome | None:
        """None = no (complete) candidate yet. Ambiguity (multiple
        candidates or a concurrent manual own-send in the window) is
        UNCERTAIN + session STOP: DOM cannot attribute the node."""
        state = self._load()
        entry = state["ledger"][attempt_id]
        nodes, complete, _reason = self._scan_candidates(
            binding, entry["pre_cursor"], entry["text_hash"]
        )
        if not complete:
            return None
        if not nodes:
            return None
        ambiguous = len(nodes) > 1
        if not ambiguous:
            try:
                probe = self._host.probe(binding.tab_id)
                manual = probe.get("manualOwnSends")
                ambiguous = isinstance(manual, int) and (
                    manual > entry["external_own_at_dispatch"]
                )
            except HostError:
                ambiguous = True
        if ambiguous:
            state = self._load()
            entry = state["ledger"][attempt_id]
            entry["state"] = "uncertain"
            entry["reason"] = "ambiguous_readback"
            self._audit(
                state,
                "send_uncertain",
                session_id=binding.session_id,
                attempt_id=attempt_id,
                reason="ambiguous_readback",
                candidates=len(nodes),
            )
            self._stop_locked(state, binding.session_id, "ambiguous_identity")
            self._save(state)
            return SendOutcome(SendState.UNCERTAIN, "ambiguous_readback", attempt_id)
        # A worker-side Stop may have arrived during the scan or final
        # probe, after the poll's earlier event drain.
        self._drain_host_events(binding.session_id)
        return self._mark_confirmed(
            binding, attempt_id, nodes[0], reason=confirm_reason
        )

    # -- send ---------------------------------------------------------------------------

    @staticmethod
    def _part_attempt_id(attempt_id: str, index: int, total: int) -> str:
        return attempt_id if total == 1 else f"{attempt_id}-p{index}"

    @_exclusive_delivery()
    def send(
        self,
        binding: TabBinding,
        text: str,
        *,
        attempt_id: str,
        deadline_seconds: float = 10.0,
        portion_consent: bool = False,
        single_draft_capacity_chars: int | None = None,
        continuation_verified: bool = False,
        require_verified_continuation: bool = True,
    ) -> SendOutcome:
        """One logical message: prefer ONE exact-verified draft/send.

        Strategy, in order (long messages are NEVER truncated):

        1. **Single draft (preferred).** Pilot-measured
           ``single_draft_capacity_chars`` evidence — passed here or
           registered per-binding via
           ``register_long_message_evidence`` (the O-coordinator seam:
           O never passes kwargs, so pilot setup registers evidence
           and this transport consults it) — covering the whole text
           assembles ONE exact draft submitted with ONE click. No
           portions, no continuation assumption, no consent needed.
           A single draft whose UTF-16 length exceeds the adapter
           readback cap refuses BEFORE dispatch
           (``readback_cap_exceeded``): it could never confirm.
        2. **Portions (fail-closed fallback).** Otherwise the text is
           dispatched as exactly ``portion_plan(text, capacity)``:
           deterministic fixed-size ordered portions at
           ``min(capacity, PORTION_CHARS)`` when a verified capacity
           is known (even below PORTION_CHARS), else at
           PORTION_CHARS — only with explicit ``portion_consent``
           AND verified continuation evidence
           (`continuation_verified` kwarg or registered evidence).
           The receipt reports ``parts_total == len(plan)``, the
           same count the coordinator derives from the same plan.
           Known capacity is enforced before EVERY dispatch:
           over-capacity text without consent/verification refuses
           pre-click; nothing is ever truncated to fit.
           ``require_verified_continuation`` defaults True — the
           production path fails closed; pass False ONLY in fixtures
           that intentionally model an already-verified receiver.

        Whole message and every portion are preflighted and the
        logical batch is reserved before the first dispatch. Any
        uncertainty mid-batch stops the session without retry.
        """
        deadline = check_seconds(
            deadline_seconds, name="deadline_seconds", maximum=MAX_DEADLINE_SECONDS
        )
        check_attempt_id(attempt_id)
        capacity = (
            None
            if single_draft_capacity_chars is None
            else check_single_draft_capacity(single_draft_capacity_chars)
        )
        if type(continuation_verified) is not bool or type(
            require_verified_continuation
        ) is not bool:
            raise TypeError("continuation flags must be literal booleans")
        bad_text = validate_text(text)
        if bad_text is not None:
            return SendOutcome(SendState.REFUSED, bad_text, attempt_id)
        # Evidence resolution for dispatch (per destination binding):
        # explicit per-call kwarg > per-binding registry entry for
        # THIS binding. There is no transport-level/global evidence
        # input to dispatch — the aggregate diagnostic properties
        # are never consulted here, and another binding's registry
        # entry cannot mint a send to this destination.
        stored = self._stored_long_evidence(self._load(), binding)
        if capacity is None and type(stored.get("single_draft_capacity_chars")) is int:
            capacity = stored["single_draft_capacity_chars"]
        if stored.get("continuation_verified") is True:
            continuation_verified = True
        if capacity is not None and utf16_units(text) > READBACK_MAX_UTF16_UNITS:
            return SendOutcome(
                SendState.REFUSED, "readback_cap_exceeded", attempt_id, parts_total=1
            )
        # Single deterministic portion plan (contract.portion_plan),
        # enforced BEFORE every dispatch: a known per-destination
        # capacity binds even below PORTION_CHARS — a 1500-char text
        # to a capacity-1000 binding is NOT a normal single draft.
        # Portioned plans (more than one piece) go only with explicit
        # consent + verified continuation; otherwise this refuses
        # pre-dispatch (never truncated, never over the measured
        # limit, zero clicks) and reports parts_total == len(plan),
        # the exact count the coordinator's receipt check derives
        # from the same plan.
        single_draft = capacity is not None and len(text) <= capacity
        portions = portion_plan(text, capacity)
        validate_cap = capacity if single_draft else portion_size(capacity)
        for portion in portions:
            bad_portion = validate_portion(portion, cap=validate_cap)
            if bad_portion is not None:
                return SendOutcome(
                    SendState.REFUSED,
                    bad_portion,
                    attempt_id,
                    parts_total=len(portions),
                )
        if len(portions) > 1 and not portion_consent:
            return SendOutcome(
                SendState.REFUSED,
                "portion_consent_required",
                attempt_id,
                parts_total=len(portions),
            )
        if (
            len(portions) > 1
            and require_verified_continuation
            and not continuation_verified
        ):
            return SendOutcome(
                SendState.REFUSED,
                "continuation_unverified",
                attempt_id,
                parts_total=len(portions),
            )
        full_hash = text_hash(text)
        self._drain_host_events(binding.session_id)
        state = self._load()
        batch = state["batches"].get(attempt_id)
        if batch is not None:
            if batch["binding_id"] != binding.binding_id or (
                batch["text_hash"] != full_hash
            ):
                return SendOutcome(
                    SendState.REFUSED,
                    "duplicate_attempt",
                    attempt_id,
                    parts_total=batch["parts_total"],
                )
            if batch["state"] in ("confirmed", "uncertain", "stopped"):
                return SendOutcome(
                    SendState.REFUSED,
                    "duplicate_attempt",
                    attempt_id,
                    parts_total=batch["parts_total"],
                    parts_confirmed=batch["parts_confirmed"],
                )
            if batch["state"] == "active":
                # This invocation acquired the whole-operation guard, so
                # no live cooperating sender owns this batch. It may have
                # been interrupted between portions: never automatically
                # continue merely because the caller skipped recovery.
                return SendOutcome(
                    SendState.REFUSED,
                    "batch_recovery_required",
                    attempt_id,
                    parts_total=batch["parts_total"],
                    parts_confirmed=batch["parts_confirmed"],
                )
        problem = self._validate(state, binding)
        if problem is not None:
            self._fail(state, binding, problem)
            return SendOutcome(
                SendState.STOPPED, problem, attempt_id, parts_total=len(portions)
            )
        inflight = [
            a
            for a in state["ledger"].values()
            if a["session_id"] == binding.session_id and a["state"] == "dispatched"
        ]
        if inflight or any(
            b["session_id"] == binding.session_id and b["state"] == "active"
            and b["attempt_id"] != attempt_id
            for b in state["batches"].values()
        ):
            return SendOutcome(
                SendState.REFUSED,
                "send_in_progress",
                attempt_id,
                parts_total=len(portions),
            )
        uncertain = [
            a
            for a in state["ledger"].values()
            if a["session_id"] == binding.session_id and a["state"] == "uncertain"
        ] + [
            b
            for b in state["batches"].values()
            if b["session_id"] == binding.session_id and b["state"] == "uncertain"
        ]
        if uncertain:
            return SendOutcome(
                SendState.REFUSED,
                "uncertain_pending",
                attempt_id,
                parts_total=len(portions),
            )
        part_ids = [
            self._part_attempt_id(attempt_id, i, len(portions))
            for i in range(len(portions))
        ]
        if batch is None:
            batch = {
                "attempt_id": attempt_id,
                "session_id": binding.session_id,
                "binding_id": binding.binding_id,
                "text_hash": full_hash,
                "state": "active",
                "parts_total": len(portions),
                "parts_confirmed": 0,
                "part_attempt_ids": part_ids,
            }
            state["batches"][attempt_id] = batch
            self._audit(
                state,
                "batch_reserve",
                session_id=binding.session_id,
                attempt_id=attempt_id,
                text_sha256=full_hash[:16],
                parts_total=len(portions),
            )
        else:
            batch["state"] = "active"
            if batch["parts_confirmed"] > 0 and all(
                state["ledger"].get(pid, {}).get("state") != "confirmed"
                for pid in part_ids[: batch["parts_confirmed"]]
            ):
                batch["parts_confirmed"] = 0
        confirmed = batch["parts_confirmed"]
        self._save(state)
        last_node: int | None = None
        last_reason = "readback_found"
        for index, portion in enumerate(portions):
            part_id = part_ids[index]
            if index < confirmed:
                entry = self._load()["ledger"].get(part_id)
                if entry is not None:
                    last_node = entry["node_id"]
                continue
            entry = self._load()["ledger"].get(part_id)
            if entry is not None and entry["state"] == "confirmed":
                confirmed = index + 1
                last_node = entry["node_id"]
                state = self._load()
                state["batches"][attempt_id]["parts_confirmed"] = confirmed
                self._save(state)
                continue
            outcome = self._send_one(
                binding,
                portion,
                attempt_id=part_id,
                deadline_seconds=deadline,
                capacity_chars=capacity if single_draft else None,
            )
            if outcome.state is SendState.CONFIRMED:
                confirmed = index + 1
                last_node = outcome.message_node_id
                last_reason = outcome.reason
                state = self._load()
                state["batches"][attempt_id]["parts_confirmed"] = confirmed
                self._save(state)
                continue
            state = self._load()
            live = state["batches"][attempt_id]
            live["parts_confirmed"] = confirmed
            if outcome.state is SendState.REFUSED:
                live["state"] = "refused" if confirmed == 0 else "active"
            elif outcome.state is SendState.UNCERTAIN:
                live["state"] = "uncertain"
            else:
                live["state"] = "stopped"
            self._save(state)
            return replace(
                outcome,
                attempt_id=attempt_id,
                part_index=index,
                parts_total=len(portions),
                parts_confirmed=confirmed,
                message_node_id=last_node,
            )
        state = self._load()
        live_batch = state["batches"][attempt_id]
        self._refresh_batch(state, live_batch)
        if live_batch["parts_confirmed"] != live_batch["parts_total"]:
            live_batch["state"] = "uncertain"
            self._stop_locked(state, binding.session_id, "receipt_state_changed")
            self._save(state)
            return SendOutcome(SendState.UNCERTAIN, "receipt_state_changed", attempt_id,
                               part_index=len(portions) - 1, parts_total=len(portions),
                               parts_confirmed=live_batch["parts_confirmed"])
        self._audit(
            state,
            "batch_confirmed",
            session_id=binding.session_id,
            attempt_id=attempt_id,
            parts_total=len(portions),
        )
        self._save(state)
        return SendOutcome(
            SendState.CONFIRMED,
            last_reason,
            attempt_id,
            last_node,
            part_index=len(portions) - 1,
            parts_total=len(portions),
            parts_confirmed=confirmed,
        )

    def _send_one(
        self,
        binding: TabBinding,
        text: str,
        *,
        attempt_id: str,
        deadline_seconds: float,
        capacity_chars: int | None = None,
    ) -> SendOutcome:
        deadline = check_seconds(
            deadline_seconds, name="deadline_seconds", maximum=MAX_DEADLINE_SECONDS
        )
        portion_hash = text_hash(text) if isinstance(text, str) else ""
        state = self._load()
        problem = self._validate(state, binding)
        if problem is not None:
            self._fail(state, binding, problem)
            return SendOutcome(SendState.STOPPED, problem, attempt_id)
        entry = state["ledger"].get(attempt_id)
        if entry is not None:
            if entry["text_hash"] != portion_hash or (
                entry["binding_id"] != binding.binding_id
            ):
                return SendOutcome(SendState.REFUSED, "duplicate_attempt", attempt_id)
            if entry["state"] in ("dispatched", "confirmed", "uncertain"):
                return SendOutcome(SendState.REFUSED, "duplicate_attempt", attempt_id)
        inflight = [
            a
            for a in state["ledger"].values()
            if a["session_id"] == binding.session_id and a["state"] == "dispatched"
        ]
        if inflight:
            return SendOutcome(SendState.REFUSED, "send_in_progress", attempt_id)
        pending = [
            a
            for a in state["ledger"].values()
            if a["session_id"] == binding.session_id and a["state"] == "uncertain"
        ]
        if pending:
            return SendOutcome(SendState.REFUSED, "uncertain_pending", attempt_id)
        # Single-draft sends carry pilot-measured capacity evidence;
        # portion sends keep the PORTION_CHARS cap. The whole text must
        # fit the cap — an over-cap attempt refuses, never truncates.
        bad_portion = validate_portion(
            text, cap=capacity_chars if capacity_chars is not None else PORTION_CHARS
        )
        if bad_portion is not None:
            return SendOutcome(SendState.REFUSED, bad_portion, attempt_id)
        try:
            probe = self._host.probe(binding.tab_id)
        except HostError as exc:
            return self._mark_uncertain_precheck(binding, attempt_id, exc.reason)
        pre_cursor = int(probe.get("lastNodeId") or 0)
        # Snapshot only (emptiness bool, never draft content): an
        # explicitly non-empty composer at probe time refuses before
        # dispatch below. The adapter's synchronous in-page guard
        # remains the atomic authority for edits after this snapshot.
        probe_composer_empty = probe.get("composerEmpty")
        manual = probe.get("manualOwnSends")
        external = manual if isinstance(manual, int) else 0
        entry = _Attempt(
            attempt_id=attempt_id,
            session_id=binding.session_id,
            binding_id=binding.binding_id,
            text_hash=portion_hash,
            state="dispatched",
            reason="dispatching",
            pre_cursor=pre_cursor,
            page_instance_id=binding.page_instance_id,
            external_own_at_dispatch=external,
            dispatch_evidence="dispatching",
        )
        state = self._load()
        state["ledger"][attempt_id] = asdict(entry)
        self._audit(
            state,
            "send_dispatch",
            session_id=binding.session_id,
            attempt_id=attempt_id,
            text_sha256=portion_hash[:16],
            text_len=len(text),
            pre_cursor=pre_cursor,
        )
        self._save(state)
        # Re-validate identity/stop immediately before dispatch; failure
        # here is still proven pre-click (attempt REFUSED, session STOPPED).
        state = self._load()
        problem = self._validate(state, binding)
        if problem is not None:
            self._stop_locked(state, binding.session_id, problem)
            entry = state["ledger"][attempt_id]
            entry["state"] = "refused"
            entry["reason"] = problem
            self._audit(
                state,
                "send_refused",
                session_id=binding.session_id,
                attempt_id=attempt_id,
                reason=problem,
            )
            self._save(state)
            return SendOutcome(SendState.STOPPED, problem, attempt_id)
        if probe_composer_empty is False:
            # The probe snapshot proved a non-empty composer (an owner
            # draft, whitespace included) before dispatch: refuse
            # WITHOUT composing, and stop the session so no retry can
            # race the owner's typing. Only the reason atom is kept —
            # draft content never enters outcomes/audit. If the field
            # is absent/None (older host), the adapter's synchronous
            # in-page guard below remains the authority.
            outcome = self._mark_refused(binding, attempt_id, "composer_not_empty")
            state = self._load()
            self._stop_locked(state, binding.session_id, "composer_not_empty")
            self._save(state)
            return outcome
        identity = {
            "origin": binding.origin,
            "conversationKey": binding.conversation_key,
            "pageInstanceId": binding.page_instance_id,
        }
        try:
            result = self._host_compose(binding, text, attempt_id, identity)
        except AckLost:
            state = self._load()
            if attempt_id in state["ledger"]:
                state["ledger"][attempt_id]["dispatch_evidence"] = "ack_lost"
                self._save(state)
            return self._after_possible_dispatch(binding, attempt_id)
        except PreDispatchRefused as exc:
            # Host proved refusal before any page effect (e.g. the
            # worker's stop latch decided while our local mirror had
            # not drained the stop event yet). This is proven
            # pre-dispatch: clean STOPPED, zero clicks - never
            # UNCERTAIN. (An already-in-flight dispatch that later
            # meets STOP still lands UNCERTAIN via readback polling.)
            self._mark_refused(binding, attempt_id, exc.reason)
            state = self._load()
            self._stop_locked(state, binding.session_id, exc.reason)
            self._save(state)
            return SendOutcome(SendState.STOPPED, exc.reason, attempt_id)
        except HostError as exc:
            return self._mark_uncertain(
                binding, attempt_id, f"host_error:{exc.reason}"
            )
        if not result.get("clicked"):
            reason = result.get("reason", "refused")
            outcome = self._mark_refused(binding, attempt_id, reason)
            if reason in ("composer_not_empty", "draft_mismatch"):
                # Ambiguous manual activity in the designated tab
                # (an owner draft exists the adapter must not
                # overwrite, or the written draft did not verify).
                # Stop the session rather than let any coordinator
                # retry into the owner's draft. Reason codes only —
                # draft content never enters outcomes or audit.
                state = self._load()
                self._stop_locked(state, binding.session_id, reason)
                self._save(state)
            return outcome
        if result.get("stoppedDuringFlight") is True:
            # The click dispatched, but STOP was processed before the
            # worker evaluated the outcome. Delivery may or may not be
            # visible in readback; never confirm after an owner stop
            # and never retry. Mirror the stop locally, ledger UNCERTAIN.
            state = self._load()
            if attempt_id in state["ledger"]:
                state["ledger"][attempt_id]["dispatch_evidence"] = (
                    "clicked_stopped_during_flight"
                )
            self._stop_locked(state, binding.session_id, "owner_stop")
            self._save(state)
            return self._mark_uncertain(binding, attempt_id, "stopped_during_flight")
        state = self._load()
        state["ledger"][attempt_id]["dispatch_evidence"] = "clicked"
        self._save(state)
        return self._poll_readback(binding, attempt_id, deadline)

    def _mark_uncertain_precheck(
        self, binding: TabBinding, attempt_id: str, reason: str
    ) -> SendOutcome:
        # Probe failed before any ledger write: proven pre-dispatch, but
        # the platform is gone — stop the session rather than guess.
        state = self._load()
        self._stop_locked(state, binding.session_id, reason)
        self._save(state)
        return SendOutcome(SendState.STOPPED, reason, attempt_id)

    def _poll_readback(
        self, binding: TabBinding, attempt_id: str, deadline: float
    ) -> SendOutcome:
        started = self._clock.monotonic()
        while True:
            # A worker-side STOP arriving during readback must flip the
            # outcome to UNCERTAIN, never CONFIRMED: drain host events
            # before trusting the local stopped set.
            self._drain_host_events(binding.session_id)
            state = self._load()
            if binding.session_id in state["stopped"]:
                entry = state["ledger"].get(attempt_id)
                if entry and entry["state"] == "dispatched":
                    return self._mark_uncertain(
                        binding, attempt_id, "stopped_during_readback"
                    )
                return SendOutcome(
                    SendState.STOPPED,
                    state["stopped"][binding.session_id],
                    attempt_id,
                )
            outcome = self._evaluate_readback(binding, attempt_id)
            if outcome is not None:
                return outcome
            if self._clock.monotonic() - started >= deadline:
                return self._mark_uncertain(
                    binding, attempt_id, "readback_timeout"
                )
            self._clock.sleep(POLL_INTERVAL_SECONDS)

    def _after_possible_dispatch(
        self, binding: TabBinding, attempt_id: str
    ) -> SendOutcome:
        outcome = self._evaluate_readback(binding, attempt_id)
        if outcome is not None:
            if outcome.state is SendState.CONFIRMED:
                return replace(outcome, reason="ack_lost")
            return outcome
        return self._mark_uncertain(binding, attempt_id, "ack_lost")

    # -- outcome markers -------------------------------------------------------------

    def _mark_confirmed(
        self,
        binding: TabBinding,
        attempt_id: str,
        node_id: int,
        reconciled: bool = False,
        reason: str = "readback_found",
    ) -> SendOutcome:
        # Serialize receipt commits with other storage writes, but never
        # hold the stop lock across I/O: Stop must latch immediately.
        with self._state_lock:
            state = self._load()
            entry = state["ledger"][attempt_id]
            if entry["state"] == "confirmed":
                return SendOutcome(SendState.CONFIRMED, entry["reason"],
                                   attempt_id, entry["node_id"])
            if binding.session_id in state["stopped"]:
                return self._mark_uncertain(binding, attempt_id, "stopped_during_readback")
            with self._local_stop_lock:
                if binding.session_id in self._local_stopped:
                    stopped = True
                else:
                    stopped = False
                    self._pending_confirmations[attempt_id] = copy.deepcopy(entry)
            if stopped:
                return self._mark_uncertain(binding, attempt_id, "stopped_during_readback")
            release_pending = True
            try:
                entry["state"] = "confirmed"
                entry["reason"] = reason
                entry["node_id"] = node_id
                # Write a durable provisional marker before finalizing; a
                # fresh transport treats an interrupted marker as uncertain.
                entry["receipt_pending"] = True
                self._save(state)
                with self._local_stop_lock:
                    stopped = binding.session_id in self._local_stopped
                if not stopped:
                    state = self._load(include_pending=True)
                    state["ledger"][attempt_id].pop("receipt_pending", None)
                    self._save(state)
                    # Another transport may have conservatively recovered
                    # the provisional row while we were writing. Never
                    # return a confirmed receipt that storage does not hold.
                    committed = self._load(include_pending=True)["ledger"].get(attempt_id, {})
                    if (committed.get("state") != "confirmed"
                            or committed.get("node_id") != node_id
                            or committed.get("receipt_pending") is True):
                        self.latch_stop(binding.session_id, "receipt_state_changed")
                    # Stop may have latched inside the final storage write.
                    with self._local_stop_lock:
                        stopped = binding.session_id in self._local_stopped
                        if not stopped:
                            self._pending_confirmations.pop(attempt_id, None)
                if stopped:
                    state = self._load(include_pending=True)
                    entry = state["ledger"][attempt_id]
                    entry["state"] = "uncertain"
                    entry["reason"] = "stopped_during_readback"
                    entry["node_id"] = None
                    entry.pop("receipt_pending", None)
                    self._audit(state, "send_uncertain", session_id=binding.session_id,
                                attempt_id=attempt_id, reason=entry["reason"])
                    self._save(state)
                    return SendOutcome(SendState.UNCERTAIN, entry["reason"], attempt_id)
                state = self._load()
                self._audit(state, "send_confirmed", session_id=binding.session_id,
                            attempt_id=attempt_id, node_id=node_id, reconciled=reconciled)
                self._save(state)
                return SendOutcome(SendState.CONFIRMED, reason, attempt_id, node_id)
            except Exception:
                # A failing storage write may nevertheless have applied.
                # Keep the in-process view uncertain and stop; without a
                # transactional store we cannot assert a durable receipt.
                self.latch_stop(binding.session_id, "storage_error")
                with self._local_stop_lock:
                    prior = self._pending_confirmations.get(attempt_id)
                    if prior is not None:
                        prior["state"] = "uncertain"
                        prior["reason"] = "storage_error"
                        prior["node_id"] = None
                        release_pending = False
                if prior is not None:
                    try:
                        state = self._load(include_pending=True)
                        entry = state["ledger"][attempt_id]
                        entry.update(state="uncertain", reason="storage_error", node_id=None)
                        entry.pop("receipt_pending", None)
                        self._audit(state, "send_uncertain", session_id=binding.session_id,
                                    attempt_id=attempt_id, reason="storage_error")
                        self._save(state)
                    except Exception:
                        # The local uncertain mask remains engaged. A
                        # persistently failing store cannot establish a
                        # crash-safe outcome; caller must stop the relay.
                        pass
                raise
            finally:
                if release_pending:
                    with self._local_stop_lock:
                        self._pending_confirmations.pop(attempt_id, None)

    def _mark_refused(
        self, binding: TabBinding, attempt_id: str, reason: str
    ) -> SendOutcome:
        state = self._load()
        entry = state["ledger"][attempt_id]
        entry["state"] = "refused"
        entry["reason"] = reason
        self._audit(
            state,
            "send_refused",
            session_id=binding.session_id,
            attempt_id=attempt_id,
            reason=reason,
        )
        self._save(state)
        return SendOutcome(SendState.REFUSED, reason, attempt_id)

    def _mark_uncertain(
        self, binding: TabBinding, attempt_id: str, reason: str
    ) -> SendOutcome:
        state = self._load()
        entry = state["ledger"][attempt_id]
        entry["state"] = "uncertain"
        entry["reason"] = reason
        self._audit(
            state,
            "send_uncertain",
            session_id=binding.session_id,
            attempt_id=attempt_id,
            reason=reason,
        )
        self._save(state)
        return SendOutcome(SendState.UNCERTAIN, reason, attempt_id)

    # -- reconciliation / recovery ------------------------------------------------------

    def _refresh_batch(self, state: dict, batch: dict) -> None:
        confirmed = 0
        for pid in batch["part_attempt_ids"]:
            entry = state["ledger"].get(pid)
            if entry is not None and entry["state"] == "confirmed":
                confirmed += 1
            else:
                break
        batch["parts_confirmed"] = confirmed
        if confirmed >= batch["parts_total"]:
            batch["state"] = "confirmed"
        elif batch["state"] == "confirmed":
            batch["state"] = "uncertain"

    @_exclusive_delivery()
    def reconcile(self, binding: TabBinding, attempt_id: str) -> SendOutcome:
        """Read-only resolution of an UNCERTAIN attempt or batch."""
        state = self._load()
        batch = state["batches"].get(attempt_id)
        if batch is not None:
            if batch["binding_id"] != binding.binding_id:
                return SendOutcome(
                    SendState.REFUSED, "attempt_unknown", attempt_id
                )
            if batch["state"] == "confirmed":
                self._refresh_batch(state, batch)
                if batch["state"] != "confirmed":
                    self._save(state)
                    return SendOutcome(SendState.UNCERTAIN, "receipt_state_changed", attempt_id,
                                       parts_total=batch["parts_total"],
                                       parts_confirmed=batch["parts_confirmed"])
                last = state["ledger"].get(batch["part_attempt_ids"][-1], {})
                return SendOutcome(
                    SendState.CONFIRMED,
                    "reconciled",
                    attempt_id,
                    last.get("node_id"),
                    part_index=batch["parts_total"] - 1,
                    parts_total=batch["parts_total"],
                    parts_confirmed=batch["parts_total"],
                )
            if batch["state"] not in ("uncertain", "active"):
                return SendOutcome(
                    SendState.REFUSED, "not_reconcilable", attempt_id
                )
            self._refresh_batch(state, batch)
            target_id = None
            target_index = None
            for index in range(batch["parts_confirmed"], batch["parts_total"]):
                pid = batch["part_attempt_ids"][index]
                entry = state["ledger"].get(pid)
                if entry is not None and entry["state"] in ("uncertain", "dispatched"):
                    target_id, target_index = pid, index
                    break
            if target_id is None:
                return SendOutcome(
                    SendState.UNCERTAIN,
                    "still_uncertain",
                    attempt_id,
                    parts_total=batch["parts_total"],
                    parts_confirmed=batch["parts_confirmed"],
                )
            problem = self._validate(state, binding)
            if problem is not None:
                self._fail(state, binding, problem)
                return SendOutcome(SendState.STOPPED, problem, attempt_id)
            outcome = self._evaluate_readback(
                binding, target_id, confirm_reason="reconciled"
            )
            if outcome is None:
                fresh = self._load()
                latch = fresh["stopped"].get(binding.session_id)
                if latch is not None:
                    return SendOutcome(SendState.STOPPED, latch, attempt_id)
                return SendOutcome(
                    SendState.UNCERTAIN,
                    "still_uncertain",
                    attempt_id,
                    parts_total=batch["parts_total"],
                    parts_confirmed=batch["parts_confirmed"],
                )
            state = self._load()
            live = state["batches"][attempt_id]
            if outcome.state is SendState.CONFIRMED:
                self._refresh_batch(state, live)
                if live["state"] == "uncertain":
                    live["state"] = "active"
            else:
                live["state"] = "uncertain"
            self._save(state)
            return replace(
                outcome,
                attempt_id=attempt_id,
                part_index=target_index,
                parts_total=live["parts_total"],
                parts_confirmed=live["parts_confirmed"],
            )
        entry = state["ledger"].get(attempt_id)
        if entry is None or entry["binding_id"] != binding.binding_id:
            return SendOutcome(SendState.REFUSED, "attempt_unknown", attempt_id)
        if entry["state"] == "confirmed":
            return SendOutcome(
                SendState.CONFIRMED, entry["reason"], attempt_id, entry["node_id"]
            )
        if entry["state"] not in ("uncertain", "dispatched"):
            return SendOutcome(SendState.REFUSED, "not_reconcilable", attempt_id)
        problem = self._validate(state, binding)
        if problem is not None:
            self._fail(state, binding, problem)
            return SendOutcome(SendState.STOPPED, problem, attempt_id)
        outcome = self._evaluate_readback(
            binding, attempt_id, confirm_reason="reconciled"
        )
        if outcome is not None:
            return outcome
        fresh = self._load()
        latch = fresh["stopped"].get(binding.session_id)
        if latch is not None:
            return SendOutcome(SendState.STOPPED, latch, attempt_id)
        return SendOutcome(SendState.UNCERTAIN, "still_uncertain", attempt_id)

    @_exclusive_delivery(recovery=True)
    def recover_inflight(self, session_id: str) -> list[str]:
        """Mark interrupted sends and orphaned active batches uncertain.

        An active batch may have no dispatched part if the process died
        between portions; that still requires explicit reconciliation.
        """
        state = self._load()
        recovered = []
        for entry in state["ledger"].values():
            if (entry["session_id"] == session_id and
                    (entry["state"] == "dispatched" or entry.get("receipt_pending") is True)):
                entry["state"] = "uncertain"
                entry["reason"] = "host_restarted"
                entry["node_id"] = None
                entry.pop("receipt_pending", None)
                recovered.append(entry["attempt_id"])
                self._audit(
                    state,
                    "send_uncertain",
                    session_id=session_id,
                    attempt_id=entry["attempt_id"],
                    reason="host_restarted",
                )
        for batch in state["batches"].values():
            if batch["session_id"] != session_id or batch["state"] != "active":
                continue
            # Even without an in-flight part, a crash may have happened
            # after reservation or between confirmed multipart portions.
            # Coordinator judgments and progress are not durable, so do
            # not silently resume or start an unrelated send after restart.
            batch["state"] = "uncertain"
            if not any(pid in recovered for pid in batch["part_attempt_ids"]):
                recovered.append(batch["attempt_id"])
            self._audit(
                state,
                "batch_uncertain",
                session_id=session_id,
                attempt_id=batch["attempt_id"],
                reason="host_restarted",
            )
        if recovered:
            self._save(state)
        return recovered


def _hash(text: str) -> str:
    return text_hash(text)
