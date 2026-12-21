"""Issue #220 (Z lane): scoped Chrome-tab transport — MOCK-ONLY prototype.

This file is the executable mock for the interface proposed to O in #219.
It contains, in one Z-owned test module:

* ``FakeArenaPage`` — a fake Arena-like chat page (no real Arena, ever);
* ``FakeBrowserHost`` — a fake Chrome: tabs, owner focus, extension
  installed/host-permission switches, discarded tabs, service-worker
  kills, browser restarts, and ``chrome.scripting``-style injection
  that never activates or focuses any tab;
* ``ArenaContentAdapter`` semantics, executed against the fake page —
  the same steps the proposed content script would run in the page;
* ``ScopedTabTransport`` — the coordinator-side client proposed for O:
  explicit owner designation, immutable session-scoped binding,
  write-ahead attempt ledger, readback-confirmed sends, UNCERTAIN
  handling that never auto-retries, visible stop/expiry state, and
  hash/length-only audit records (no message text anywhere in logs);
* compact MV3 extension JS skeletons (manifest + service worker +
  content adapter) kept as string constants for ``node --check`` only.
  They are NOT installed in any browser and prove nothing about the
  real Arena site. Production extension files under a new
  ``browser/elaria-arena-link/`` subtree are deliberately absent from
  this PR: per README Wave-1 rules a new path needs a reviewed
  map-only OWNERS.yaml change by Z first (see the RPT-Z report).

Nothing here talks to a network, a real browser profile, a cookie, a
token, or a keyboard. The transport has no focus/activate/keyboard
operation at all; tests prove the owner's focused tab never changes.

Real-browser proof is honestly skipped when no Chrome/Chromium exists
in the environment (``test_real_chrome_pilot_probe``). A simulated pass
is never presented as a working Arena integration.
"""

from __future__ import annotations

import hashlib
import json
import math
import re
import shutil
import subprocess
import uuid
from dataclasses import asdict, dataclass, field, replace
from enum import Enum

import pytest

# ---------------------------------------------------------------------------
# Caps (INVARIANTS I3: deadlines/caps are total and hostile values rejected)
# ---------------------------------------------------------------------------

PORTION_CHARS = 2000  # one Arena message portion; longer texts continue visibly
MAX_TOTAL_CHARS = 200_000  # resource bound for one logical message, refusal is explicit
MAX_TEXT_CHARS = PORTION_CHARS  # legacy alias (single-portion size)
MAX_READ_BATCH = 50
MAX_MESSAGE_CHARS = 20_000
MAX_TTL_SECONDS = 8 * 3600
MAX_DEADLINE_SECONDS = 60.0
POLL_INTERVAL_SECONDS = 0.5
AUDIT_RING = 200

ARENA_ORIGIN = "https://arena.ai"
_CONVERSATION_KEY = re.compile(r"[A-Za-z0-9_-]{1,128}\Z")
_REASON = re.compile(r"[a-z][a-z0-9_]{0,63}\Z")


def _text_hash(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _check_seconds(value, *, name: str, maximum: float) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise TypeError(f"{name} must be a number")
    number = float(value)
    if math.isnan(number) or math.isinf(number) or number <= 0 or number > maximum:
        raise ValueError(f"{name} outside allowed range (0, {maximum}]")
    return number


def _check_reason(reason: str) -> str:
    if not isinstance(reason, str) or not _REASON.fullmatch(reason):
        raise ValueError("reason must be a short snake_case atom")
    return reason


# ---------------------------------------------------------------------------
# Fake clock (all deadlines are measured on this injected clock)
# ---------------------------------------------------------------------------


class FakeClock:
    def __init__(self, start: float = 1_700_000_000.0) -> None:
        self._now = float(start)

    def now(self) -> float:
        return self._now

    def advance(self, seconds: float) -> None:
        self._now += seconds


# ---------------------------------------------------------------------------
# Fake Arena page (the "web page" the content adapter runs against)
# ---------------------------------------------------------------------------


@dataclass
class FakeMessage:
    node_id: int
    role: str  # "own" | "assistant"
    text: str


@dataclass
class FakeArenaPage:
    """One loaded document of a fake Arena-like conversation page."""

    url: str
    conversation_key: str
    clock: FakeClock
    messages: list[FakeMessage] = field(default_factory=list)
    streaming: bool = False
    login_wall: bool = False
    composer_present: bool = True
    send_present: bool = True
    # Fault knobs for lifecycle/ack tests. Defaults are the happy path.
    ack_behavior: str = "ok"  # "ok" | "drop" (result lost after the click)
    drop_send: bool = False  # click happens, message silently never lands
    corrupt_draft: bool = False  # composer value differs from intent at click time
    send_delay_seconds: float = 0.0
    read_hook: object = None  # trusted test hook: callable(page), never input
    manual_own_sends: int = 0  # owner typed-and-sent in the page outside the transport
    composer_value: str = ""

    page_instance_id: str = field(default_factory=lambda: uuid.uuid4().hex)
    sent_attempt_ids: set[str] = field(default_factory=set)
    click_count: int = 0
    _next_node: int = field(default=0)
    _pending: list[tuple[float, FakeMessage]] = field(default_factory=list)

    @property
    def origin(self) -> str:
        return self.url.split("/")[0] + "//" + self.url.split("/")[2]

    def seed(self, role: str, text: str) -> int:
        self._next_node += 1
        self.messages.append(FakeMessage(self._next_node, role, text))
        return self._next_node

    def simulate_user_send(self, text: str) -> int:
        """The owner manually sends in this page (concurrent same-text risk)."""
        self.manual_own_sends += 1
        return self.seed("own", text)

    def materialize_due(self) -> None:
        now = self.clock.now()
        due = [m for when, m in self._pending if when <= now]
        self._pending = [(w, m) for w, m in self._pending if w > now]
        self.messages.extend(due)
        self.messages.sort(key=lambda m: m.node_id)

    def last_node_id(self) -> int:
        self.materialize_due()
        return self._next_node

    # -- document lifecycle simulations ------------------------------------

    def reload(self) -> None:
        """Same conversation, new document: page_instance_id changes."""
        self.page_instance_id = uuid.uuid4().hex
        self.sent_attempt_ids = set()
        self._pending = []

    def navigate_spa(self, other: FakeArenaPage) -> None:
        """SPA navigation: same document, different conversation content."""
        self.url = other.url
        self.conversation_key = other.conversation_key
        self.messages = list(other.messages)
        self._next_node = other._next_node

    # -- content-adapter operations (run "in the page") ---------------------

    def probe(self) -> dict:
        self.materialize_due()
        return {
            "origin": self.origin,
            "conversation_key": self.conversation_key,
            "page_instance_id": self.page_instance_id,
            "login_wall": self.login_wall,
            "composer_present": self.composer_present and not self.login_wall,
            "send_present": self.send_present and not self.login_wall,
            "streaming": self.streaming,
            "last_node_id": self._next_node,
            "manual_own_sends": self.manual_own_sends,
        }

    def read_messages(self, after_node_id: int, limit: int) -> list[dict]:
        self.materialize_due()
        if callable(self.read_hook):
            self.read_hook(self)
        out = []
        for msg in self.messages:
            if msg.node_id <= after_node_id:
                continue
            text = msg.text[:MAX_MESSAGE_CHARS]
            out.append(
                {
                    "node_id": msg.node_id,
                    "role": msg.role,
                    "text": text,
                    "truncated": len(msg.text) > MAX_MESSAGE_CHARS,
                }
            )
            if len(out) >= limit:
                break
        return out

    def compose_and_send(
        self,
        text: str,
        attempt_id: str,
        expected_origin: str | None = None,
        expected_conversation_key: str | None = None,
        expected_page_instance_id: str | None = None,
    ) -> dict:
        """Page-side send. Identity is re-checked in-page immediately before
        the click (the injected unit is atomic), the draft is verified
        exactly, and only then is Send clicked once. All refusals here
        are proven pre-click."""
        if expected_origin is not None and self.origin != expected_origin:
            return {"clicked": False, "reason": "identity_changed"}
        if (
            expected_conversation_key is not None
            and self.conversation_key != expected_conversation_key
        ):
            return {"clicked": False, "reason": "identity_changed"}
        if (
            expected_page_instance_id is not None
            and self.page_instance_id != expected_page_instance_id
        ):
            return {"clicked": False, "reason": "identity_changed"}
        if self.login_wall:
            return {"clicked": False, "reason": "login_wall"}
        if not self.composer_present or not self.send_present:
            return {"clicked": False, "reason": "composer_missing"}
        if self.streaming:
            return {"clicked": False, "reason": "streaming"}
        if attempt_id in self.sent_attempt_ids:
            return {"clicked": False, "reason": "duplicate_attempt_in_page"}
        # Compose, then verify the draft is EXACTLY the intended text.
        self.composer_value = text[:-1] if self.corrupt_draft else text
        if self.composer_value != text:
            return {"clicked": False, "reason": "draft_mismatch"}
        # Write the attempt marker BEFORE the click (in-page write-ahead).
        self.sent_attempt_ids.add(attempt_id)
        self.click_count += 1
        self.composer_value = ""
        if self.drop_send:
            return {"clicked": True, "reason": "ok"}
        self._next_node += 1
        msg = FakeMessage(self._next_node, "own", text)
        if self.send_delay_seconds > 0:
            self._pending.append((self.clock.now() + self.send_delay_seconds, msg))
        else:
            self.messages.append(msg)
        return {"clicked": True, "reason": "ok"}


# ---------------------------------------------------------------------------
# Fake browser host (Chrome + extension platform simulation)
# ---------------------------------------------------------------------------


class HostError(Exception):
    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


class AckLost(HostError):
    pass


@dataclass
class FakeTab:
    tab_id: int
    page: FakeArenaPage
    discarded: bool = False


class FakeSessionStorage:
    """Simulates chrome.storage.session: survives SW kills within one
    browser run; cleared by a browser restart. JSON round-trip on write."""

    def __init__(self) -> None:
        self._data: dict = {}

    def get(self, key: str):
        return json.loads(json.dumps(self._data.get(key)))

    def set(self, key: str, value) -> None:
        self._data[key] = json.loads(json.dumps(value))

    def clear(self) -> None:
        self._data.clear()


class FakeBrowserHost:
    """Tabs + owner focus + extension platform switches + SW lifecycle.

    ``activate_tab`` exists ONLY so tests can prove the transport never
    calls it (via ``host.calls``). Scripting injection deliberately has
    no activation/focus side effect, mirroring chrome.scripting.
    """

    def __init__(self, clock: FakeClock) -> None:
        self.clock = clock
        self.tabs: dict[int, FakeTab] = {}
        self._next_tab_id = 100
        self.user_focused_tab_id: int | None = None
        self.window_focused = True
        self.extension_installed = True
        self.granted_origins: set[str] = {ARENA_ORIGIN}
        self.storage = FakeSessionStorage()
        self.calls: list[tuple] = []

    # -- owner actions (never used by the transport) ------------------------

    def open_tab(self, page: FakeArenaPage) -> int:
        self._next_tab_id += 1
        self.tabs[self._next_tab_id] = FakeTab(self._next_tab_id, page)
        return self._next_tab_id

    def focus_tab(self, tab_id: int) -> None:
        self.user_focused_tab_id = tab_id

    def activate_tab(self, tab_id: int) -> None:  # owner-only; transport must not
        self.calls.append(("activate_tab", tab_id))
        self.user_focused_tab_id = tab_id

    # -- platform lifecycle --------------------------------------------------

    def kill_service_worker(self) -> None:
        self.calls.append(("sw_kill",))

    def restart_browser(self, pages: list[FakeArenaPage]) -> list[int]:
        """New tab ids, session storage cleared (binding cannot survive)."""
        self.tabs = {}
        self.storage.clear()
        self.user_focused_tab_id = None
        return [self.open_tab(p) for p in pages]

    def close_tab(self, tab_id: int) -> None:
        self.tabs.pop(tab_id, None)

    def discard_tab(self, tab_id: int) -> None:
        self.tabs[tab_id].discarded = True

    def replace_tab_document(self, tab_id: int, page: FakeArenaPage) -> None:
        """Same tab id, brand-new document (prerender swap / replaced tab)."""
        self.tabs[tab_id].page = page
        self.tabs[tab_id].discarded = False

    # -- chrome.tabs / chrome.scripting surface used by the transport --------

    def tabs_get(self, tab_id: int) -> FakeTab:
        self.calls.append(("tabs_get", tab_id))
        tab = self.tabs.get(tab_id)
        if tab is None:
            raise HostError("tab_gone")
        return tab

    def scripting_execute(self, tab_id: int, func: str, args: tuple = ()):
        self.calls.append(("scripting", tab_id, func))
        if not self.extension_installed:
            raise HostError("extension_unavailable")
        tab = self.tabs.get(tab_id)
        if tab is None:
            raise HostError("tab_gone")
        if tab.discarded:
            raise HostError("tab_discarded")
        if tab.page.origin not in self.granted_origins:
            raise HostError("host_permission_missing")
        result = getattr(tab.page, func)(*args)
        if func == "compose_and_send" and tab.page.ack_behavior == "drop":
            raise AckLost("ack_lost")
        return result


# ---------------------------------------------------------------------------
# Transport contract proposed to O (#219)
# ---------------------------------------------------------------------------


class SendState(Enum):
    CONFIRMED = "confirmed"
    REFUSED = "refused"  # proven pre-dispatch: safe to retry (new intent)
    UNCERTAIN = "uncertain"  # possibly dispatched: NEVER auto-retry
    STOPPED = "stopped"


@dataclass(frozen=True)
class TabBinding:
    binding_id: str
    session_id: str
    tab_id: int
    origin: str
    conversation_key: str
    page_instance_id: str
    expires_at: float


@dataclass(frozen=True)
class BindOutcome:
    ok: bool
    binding: TabBinding | None
    reason: str  # "ok" or a snake_case refusal atom


@dataclass(frozen=True)
class ReadOutcome:
    ok: bool
    messages: tuple[dict, ...]
    next_cursor: int
    reason: str


@dataclass(frozen=True)
class SendOutcome:
    state: SendState
    reason: str
    attempt_id: str
    message_node_id: int | None = None
    # Ordered-portion accounting for long logical messages (single sends: 1/0|1).
    part_index: int = 0
    parts_total: int = 1
    parts_confirmed: int = 0


@dataclass
class _Attempt:
    attempt_id: str
    session_id: str
    binding_id: str
    text_hash: str
    state: str  # prepared|dispatched|confirmed|refused|uncertain
    reason: str = ""
    node_id: int | None = None
    # Identity snapshot taken at dispatch. Readback may only confirm from
    # nodes AFTER pre_cursor in this exact page instance; older identical
    # messages can never confirm a newer send (review #222 regression).
    pre_cursor: int = 0
    page_instance_id: str = ""
    external_own_at_dispatch: int = 0
    dispatch_evidence: str = ""  # clicked|ack_lost|host_error


def _validate_text(text) -> str | None:
    if not isinstance(text, str) or not text.strip():
        return "text_rejected"
    if len(text) > MAX_TOTAL_CHARS:
        return "text_too_long"
    for ch in text:
        code = ord(ch)
        if code == 0x7F or (code < 0x20 and ch not in "\n\t") or 0x80 <= code <= 0x9F:
            return "text_rejected"
    return None


def _validate_portion(portion) -> str | None:
    """One ordered portion of an already-validated logical message.

    Deliberately NOT strip-based: a whitespace-only portion is exact,
    legitimate content when it is part of a larger message (review
    #222 round 2 repro). Whole-message emptiness is rejected once by
    `_validate_text` at preflight, before any portion is dispatched.
    """
    if not isinstance(portion, str) or len(portion) == 0:
        return "text_rejected"
    if len(portion) > PORTION_CHARS:
        return "text_rejected"
    for ch in portion:
        code = ord(ch)
        if code == 0x7F or (code < 0x20 and ch not in "\n\t") or 0x80 <= code <= 0x9F:
            return "text_rejected"
    return None


def _split_portions(text: str, cap: int = PORTION_CHARS) -> list[str]:
    """Split into ordered portions whose concatenation is EXACTLY `text`.

    Prefers a newline boundary in the second half of the window; falls
    back to a code-point slice (Python strings slice by code point, so
    astral characters are never halved). No characters are added,
    dropped, or normalized — assembly is `"".join(portions) == text`.
    """
    portions: list[str] = []
    rest = text
    while len(rest) > cap:
        window = rest[:cap]
        cut = window.rfind("\n", cap // 2)
        cut = cut + 1 if cut >= 0 else cap
        portions.append(rest[:cut])
        rest = rest[cut:]
    portions.append(rest)
    return portions


class ScopedTabTransport:
    """Coordinator-side scoped tab transport (mock implementation).

    State lives in ``chrome.storage.session``-equivalent storage and is
    re-read on every operation, so a service-worker kill loses nothing
    except an in-flight poll (which becomes UNCERTAIN, never retried).
    The transport can only: probe/read/compose-and-send inside the one
    designated tab. It has no activate/focus/keyboard operation.
    """

    def __init__(self, host: FakeBrowserHost, clock: FakeClock) -> None:
        self._host = host
        self._clock = clock

    # -- storage helpers -----------------------------------------------------

    def _load(self) -> dict:
        state = self._host.storage.get("state")
        if state is None:
            state = {
                "bindings": {},
                "batches": {},
                "stopped": {},
                "ledger": {},
                "audit": [],
            }
        state.setdefault("batches", {})
        return state

    def _save(self, state: dict) -> None:
        # The stop latch is monotonic: a save built from a snapshot taken
        # before a stop landed must never clobber that stop (found by the
        # stop-around-dispatch regression). Existing latch reasons win.
        current = self._host.storage.get("state")
        if current:
            merged = dict(current.get("stopped", {}))
            merged.update(
                {k: v for k, v in state.get("stopped", {}).items() if k not in merged}
            )
            state = {**state, "stopped": merged}
        self._host.storage.set("state", state)

    def _audit(self, state: dict, event: str, **fields) -> None:
        row = {"event": event, "ts": int(self._clock.now())}
        row.update(fields)
        state["audit"] = (state["audit"] + [row])[-AUDIT_RING:]

    def audit_log(self) -> list[dict]:
        return list(self._load()["audit"])

    # -- visible status ------------------------------------------------------

    def status(self, session_id: str) -> dict:
        state = self._load()
        # One coordinator session may hold several immutable tab bindings
        # (O #219: exactly two tabs). Stop/uncertainty are session-wide.
        owned = [
            b for b in state["bindings"].values() if b["session_id"] == session_id
        ]
        owned.sort(key=lambda b: b["tab_id"])
        active = [
            b for b in owned if self._clock.now() <= b["expires_at"]
        ]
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
                }
                for b in owned
            ],
            "attempts": {
                s: sum(1 for a in attempts if a["state"] == s)
                for s in ("confirmed", "refused", "uncertain", "dispatched")
            },
        }

    # -- stop latch ------------------------------------------------------------

    def stop(self, session_id: str, reason: str = "owner_stop") -> None:
        _check_reason(reason)
        state = self._load()
        state["stopped"][session_id] = reason
        self._audit(state, "stop", session_id=session_id, reason=reason)
        self._save(state)

    def _stop_locked(self, state: dict, session_id: str, reason: str) -> None:
        if session_id not in state["stopped"]:
            state["stopped"][session_id] = reason
            self._audit(state, "stop", session_id=session_id, reason=reason)

    # -- binding validation (runs before EVERY operation) ---------------------

    def _validate(self, state: dict, binding: TabBinding) -> str | None:
        """Return None if the binding is live, else the stop reason.

        Every presented field — including `expires_at` — must equal the
        trusted stored binding, and expiry is enforced from the STORED
        value. A forged/extended expiry therefore fails as `wrong_tab`
        even before the stored expiry check (review #222 regression).
        """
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
        # Tab-URL check first: a navigation away from the designated origin
        # is an origin mismatch even though injection there would also be
        # denied. (Real Chrome caveat: without the broad `tabs` permission
        # a non-matching tab's URL may be empty; the pilot must confirm
        # what remains visible and fail closed on empty. See RPT-Z-220.)
        try:
            tab = self._host.tabs_get(binding.tab_id)
        except HostError as exc:
            return exc.reason
        if tab.page.origin != binding.origin:
            return "origin_mismatch"
        try:
            probe = self._host.scripting_execute(binding.tab_id, "probe")
        except HostError as exc:
            return exc.reason
        if probe["origin"] != binding.origin:
            return "origin_mismatch"
        if probe["conversation_key"] != binding.conversation_key:
            return "conversation_mismatch"
        if probe["page_instance_id"] != binding.page_instance_id:
            return "stale_page"
        if probe["login_wall"]:
            return "login_wall"
        # Re-check the stop latch LAST, from fresh storage: a stop that
        # lands during the probe above must still block dispatch.
        fresh = self._load()
        if binding.session_id in fresh["stopped"]:
            return fresh["stopped"][binding.session_id]
        return None

    def _fail_stop(self, binding: TabBinding, reason: str) -> None:
        state = self._load()
        self._stop_locked(state, binding.session_id, reason)
        self._save(state)

    # -- designate (explicit owner-delegated scope) ----------------------------

    def designate(
        self,
        session_id: str,
        tab_id: int,
        *,
        expected_origin: str,
        expected_conversation_key: str,
        ttl_seconds: float,
    ) -> BindOutcome:
        ttl = _check_seconds(ttl_seconds, name="ttl_seconds", maximum=MAX_TTL_SECONDS)
        if not _CONVERSATION_KEY.fullmatch(expected_conversation_key or ""):
            return BindOutcome(False, None, "conversation_key_invalid")
        state = self._load()
        if session_id in state["stopped"]:
            return BindOutcome(False, None, "session_stopped")
        # A session may designate several tabs (distinct conversations);
        # re-designating the same conversation while active is refused.
        for existing in state["bindings"].values():
            if (
                existing["session_id"] == session_id
                and existing["conversation_key"] == expected_conversation_key
                and self._clock.now() <= existing["expires_at"]
            ):
                return BindOutcome(False, None, "binding_exists")
        try:
            probe = self._host.scripting_execute(tab_id, "probe")
        except HostError as exc:
            return BindOutcome(False, None, exc.reason)
        if probe["origin"] != expected_origin:
            return BindOutcome(False, None, "origin_mismatch")
        if probe["conversation_key"] != expected_conversation_key:
            return BindOutcome(False, None, "conversation_mismatch")
        if probe["login_wall"]:
            return BindOutcome(False, None, "login_wall")
        if not probe["composer_present"] or not probe["send_present"]:
            return BindOutcome(False, None, "composer_missing")
        binding = TabBinding(
            binding_id=uuid.uuid4().hex,
            session_id=session_id,
            tab_id=tab_id,
            origin=probe["origin"],
            conversation_key=probe["conversation_key"],
            page_instance_id=probe["page_instance_id"],
            expires_at=self._clock.now() + ttl,
        )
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

    # -- read -------------------------------------------------------------------

    def read(self, binding: TabBinding, after_node_id: int = 0) -> ReadOutcome:
        state = self._load()
        problem = self._validate(state, binding)
        if problem is not None:
            self._stop_locked(state, binding.session_id, problem)
            self._save(state)
            return ReadOutcome(False, (), after_node_id, problem)
        try:
            rows = self._host.scripting_execute(
                binding.tab_id, "read_messages", (after_node_id, MAX_READ_BATCH)
            )
        except HostError as exc:
            self._stop_locked(state, binding.session_id, exc.reason)
            self._save(state)
            return ReadOutcome(False, (), after_node_id, exc.reason)
        cursor = rows[-1]["node_id"] if rows else after_node_id
        state = self._load()
        self._audit(
            state,
            "read",
            session_id=binding.session_id,
            count=len(rows),
            cursor=cursor,
        )
        self._save(state)
        return ReadOutcome(True, tuple(rows), cursor, "ok")

    # -- message search (readback / reconciliation; never sends) ----------------

    def _scan_candidates(
        self, binding: TabBinding, after: int, text_hash: str
    ) -> tuple[list[int], str]:
        """All own-message node ids matching `text_hash` STRICTLY AFTER
        `after` (the attempt's persisted pre-dispatch cursor).

        Returns (nodes, complete, reason). `complete` is False when ANY
        page read fails (stop/identity/lifecycle): the candidate set is
        then a partial observation and must NEVER confirm — stop,
        identity failure, and incompleteness take precedence over
        candidate evidence collected so far (review #222 round 2).
        """
        found: list[int] = []
        cursor = after
        for _ in range(20):  # bounded paging
            outcome = self.read(binding, cursor)
            if not outcome.ok:
                return found, False, outcome.reason
            for row in outcome.messages:
                if row["role"] == "own" and _text_hash(row["text"]) == text_hash:
                    found.append(row["node_id"])
            if not outcome.messages or outcome.next_cursor == cursor:
                return found, True, "ok"
            cursor = outcome.next_cursor
        return found, True, "ok"

    def _evaluate_readback(
        self, binding: TabBinding, attempt_id: str, confirm_reason: str = "readback_found"
    ) -> SendOutcome | None:
        """Decide from post-cursor candidates. None = no candidate yet.

        Exactly one candidate with no concurrent manual own-send in the
        dispatch window confirms. Zero candidates proves nothing.
        Multiple candidates, or any candidate while the owner manually
        sent during the window, is AMBIGUOUS: DOM readback cannot
        attribute the node, so the attempt stays UNCERTAIN and the whole
        session stops (fail-dark) for owner resolution.
        """
        state = self._load()
        entry = state["ledger"][attempt_id]
        nodes, complete, _reason = self._scan_candidates(
            binding, entry["pre_cursor"], entry["text_hash"]
        )
        if not complete:
            # Incomplete scan (stop/identity/failure landed mid-scan):
            # partial candidates prove nothing. Callers resolve this as
            # stopped/uncertain — never as confirmation.
            return None
        if not nodes:
            return None
        ambiguous = len(nodes) > 1
        if not ambiguous:
            try:
                probe = self._host.scripting_execute(binding.tab_id, "probe")
                ambiguous = (
                    probe["manual_own_sends"] > entry["external_own_at_dispatch"]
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
            return SendOutcome(
                SendState.UNCERTAIN, "ambiguous_readback", attempt_id
            )
        return self._mark_confirmed(
            binding, attempt_id, nodes[0], reason=confirm_reason
        )

    # -- send ---------------------------------------------------------------------

    @staticmethod
    def _part_attempt_id(attempt_id: str, index: int, total: int) -> str:
        return attempt_id if total == 1 else f"{attempt_id}-p{index}"

    def batch_status(self, attempt_id: str) -> dict:
        """Protocol-level completion semantics for portioned messages.

        A multi-portion logical message is COMPLETE only when its batch
        is `confirmed`. Anything else (active/uncertain/stopped/refused)
        is an incomplete request: the coordinator must not act on a
        partial batch (e.g. an AI reply arriving after portion 1) as if
        it were the complete message. Carries no message content.
        """
        batch = self._load()["batches"].get(attempt_id)
        if batch is None:
            return {
                "known": False,
                "attempt_id": attempt_id,
                "state": "unknown",
                "complete": False,
                "parts_confirmed": 0,
                "parts_total": 0,
            }
        return {
            "known": True,
            "attempt_id": attempt_id,
            "state": batch["state"],
            "complete": batch["state"] == "confirmed",
            "parts_confirmed": batch["parts_confirmed"],
            "parts_total": batch["parts_total"],
            "session_id": batch["session_id"],
        }

    def send(
        self,
        binding: TabBinding,
        text: str,
        *,
        attempt_id: str,
        deadline_seconds: float = 10.0,
        portion_consent: bool = False,
    ) -> SendOutcome:
        """Send one logical message, preferably as ONE exact-verified draft.

        Preferred path: when the text fits one portion (and the site
        draft accepts it — pilot-verified there), it is composed,
        draft-verified byte-exactly, and sent once. Only when a single
        draft genuinely cannot carry it may the caller opt into ordered
        portions with `portion_consent=True` (the owner/session-rule
        consent to visible continuation). Portions are confirmed in
        order, never pipelined; `batch_status()` defines completion.
        The transport adds no framing bytes to the content itself.
        """
        deadline = _check_seconds(
            deadline_seconds, name="deadline_seconds", maximum=MAX_DEADLINE_SECONDS
        )
        if not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", attempt_id or ""):
            raise ValueError("attempt_id must be a bounded atom")
        # --- Preflight EVERYTHING before the first dispatch ---------------
        bad_text = _validate_text(text)
        if bad_text is not None:
            return SendOutcome(SendState.REFUSED, bad_text, attempt_id)
        portions = _split_portions(text)
        for portion in portions:
            bad_portion = _validate_portion(portion)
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
        full_hash = _text_hash(text)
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
            # active (crash/partial) or refused (proven pre-dispatch):
            # fall through to resume/restart below.
        problem = self._validate(state, binding)
        if problem is not None:
            self._stop_locked(state, binding.session_id, problem)
            self._save(state)
            return SendOutcome(
                SendState.STOPPED,
                problem,
                attempt_id,
                parts_total=len(portions),
            )
        inflight = [
            a
            for a in state["ledger"].values()
            if a["session_id"] == binding.session_id and a["state"] == "dispatched"
        ]
        if inflight:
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
        # --- Reserve the logical batch BEFORE any part can dispatch -------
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
                batch["parts_confirmed"] = 0  # refused restart: nothing landed
        confirmed = batch["parts_confirmed"]
        self._save(state)
        # --- Ordered portion loop (sequential, never pipelined) -----------
        last_node: int | None = None
        for index, portion in enumerate(portions):
            part_id = part_ids[index]
            if index < confirmed:
                entry = self._load()["ledger"].get(part_id)
                if entry is not None:
                    last_node = entry["node_id"]
                continue
            # Self-heal the crash window between a part's ledger CONFIRMED
            # and the batch counter update: never re-click a confirmed part.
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
            )
            if outcome.state is SendState.CONFIRMED:
                confirmed = index + 1
                last_node = outcome.message_node_id
                state = self._load()
                state["batches"][attempt_id]["parts_confirmed"] = confirmed
                self._save(state)
                continue
            # Halted: persist batch state; no later portion is attempted.
            state = self._load()
            live = state["batches"][attempt_id]
            live["parts_confirmed"] = confirmed
            if outcome.state is SendState.REFUSED:
                live["state"] = "refused" if confirmed == 0 else "active"
            elif outcome.state is SendState.UNCERTAIN:
                live["state"] = "uncertain"
            else:  # STOPPED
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
        state["batches"][attempt_id]["state"] = "confirmed"
        state["batches"][attempt_id]["parts_confirmed"] = confirmed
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
            "readback_found",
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
    ) -> SendOutcome:
        deadline = _check_seconds(
            deadline_seconds, name="deadline_seconds", maximum=MAX_DEADLINE_SECONDS
        )
        text_hash = _text_hash(text) if isinstance(text, str) else ""
        state = self._load()
        problem = self._validate(state, binding)
        if problem is not None:
            self._stop_locked(state, binding.session_id, problem)
            self._save(state)
            return SendOutcome(SendState.STOPPED, problem, attempt_id)
        # Ledger checks before any dispatch.
        entry = state["ledger"].get(attempt_id)
        if entry is not None:
            if entry["text_hash"] != text_hash or entry["binding_id"] != (
                binding.binding_id
            ):
                return SendOutcome(SendState.REFUSED, "duplicate_attempt", attempt_id)
            if entry["state"] in ("dispatched", "confirmed", "uncertain"):
                return SendOutcome(SendState.REFUSED, "duplicate_attempt", attempt_id)
            # refused (proven pre-dispatch): safe to re-prepare same intent.
        # One in-flight send per session: a reentrant/concurrent send while
        # another attempt is DISPATCHED (awaiting readback) is refused
        # before it can write a ledger entry or click anything.
        inflight = [
            a
            for a in state["ledger"].values()
            if a["session_id"] == binding.session_id and a["state"] == "dispatched"
        ]
        if inflight:
            return SendOutcome(
                SendState.REFUSED, "send_in_progress", attempt_id
            )
        pending = [
            a
            for a in state["ledger"].values()
            if a["session_id"] == binding.session_id and a["state"] == "uncertain"
        ]
        if pending:
            return SendOutcome(
                SendState.REFUSED, "uncertain_pending", attempt_id
            )
        bad_text = _validate_portion(text)
        if bad_text is not None:
            return SendOutcome(SendState.REFUSED, bad_text, attempt_id)
        probe = self._host.scripting_execute(binding.tab_id, "probe")
        pre_cursor = probe["last_node_id"]
        # Write-ahead: DISPATCHED (with the pre-dispatch cursor and page
        # identity) is persisted BEFORE the click can happen. A crash
        # after this point yields UNCERTAIN, never a blind retry.
        entry = _Attempt(
            attempt_id=attempt_id,
            session_id=binding.session_id,
            binding_id=binding.binding_id,
            text_hash=text_hash,
            state="dispatched",
            reason="dispatching",
            pre_cursor=pre_cursor,
            page_instance_id=binding.page_instance_id,
            external_own_at_dispatch=probe["manual_own_sends"],
            dispatch_evidence="dispatching",
        )
        state["ledger"][attempt_id] = asdict(entry)
        self._audit(
            state,
            "send_dispatch",
            session_id=binding.session_id,
            attempt_id=attempt_id,
            text_sha256=text_hash[:16],
            text_len=len(text),
            pre_cursor=pre_cursor,
        )
        self._save(state)
        # Re-validate identity/stop immediately before dispatch. Failure
        # here is still proven pre-click, so the attempt is REFUSED (not
        # UNCERTAIN) while the session stops fail-dark.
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
        try:
            result = self._host.scripting_execute(
                binding.tab_id,
                "compose_and_send",
                (
                    text,
                    attempt_id,
                    binding.origin,
                    binding.conversation_key,
                    binding.page_instance_id,
                ),
            )
        except AckLost:
            state = self._load()
            state["ledger"][attempt_id]["dispatch_evidence"] = "ack_lost"
            self._save(state)
            return self._after_possible_dispatch(binding, attempt_id)
        except HostError as exc:  # platform died at/before the click point
            return self._mark_uncertain(
                binding, attempt_id, f"host_error:{exc.reason}"
            )
        if not result["clicked"]:
            return self._mark_refused(binding, attempt_id, result["reason"])
        state = self._load()
        state["ledger"][attempt_id]["dispatch_evidence"] = "clicked"
        self._save(state)
        return self._poll_readback(binding, attempt_id, deadline)

    def _poll_readback(
        self, binding: TabBinding, attempt_id: str, deadline: float
    ) -> SendOutcome:
        started = self._clock.now()
        while True:
            state = self._load()
            if binding.session_id in state["stopped"]:
                # Stop observed before readback evidence: never confirm.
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
            if self._clock.now() - started >= deadline:
                return self._mark_uncertain(
                    binding, attempt_id, "readback_timeout"
                )
            self._clock.advance(POLL_INTERVAL_SECONDS)

    def _after_possible_dispatch(
        self, binding: TabBinding, attempt_id: str
    ) -> SendOutcome:
        outcome = self._evaluate_readback(binding, attempt_id)
        if outcome is not None:
            if outcome.state is SendState.CONFIRMED:
                return replace(outcome, reason="ack_lost")
            return outcome
        return self._mark_uncertain(binding, attempt_id, "ack_lost")

    def _mark_confirmed(
        self,
        binding: TabBinding,
        attempt_id: str,
        node_id: int,
        reconciled: bool = False,
        reason: str = "readback_found",
    ) -> SendOutcome:
        state = self._load()
        entry = state["ledger"][attempt_id]
        entry["state"] = "confirmed"
        entry["reason"] = reason
        entry["node_id"] = node_id
        self._audit(
            state,
            "send_confirmed",
            session_id=binding.session_id,
            attempt_id=attempt_id,
            node_id=node_id,
            reconciled=reconciled,
        )
        self._save(state)
        return SendOutcome(SendState.CONFIRMED, reason, attempt_id, node_id)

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

    # -- reconciliation (read-only; the only exit from UNCERTAIN) ----------------

    def _refresh_batch(self, state: dict, batch: dict) -> None:
        """Recompute a batch's confirmed prefix from part ledger entries."""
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

    def reconcile(self, binding: TabBinding, attempt_id: str) -> SendOutcome:
        """Read-only resolution of an UNCERTAIN attempt or batch.

        Batch form: reconciles the first unconfirmed part, refreshes the
        batch counter, and reports protocol-level completion via the
        parts fields (`batch_status` is the durable view). Legacy form
        (a bare part ledger entry, e.g. written pre-batch) is retained.
        An incomplete scan never confirms: if the session stopped or
        identity failed during the scan, the outcome is STOPPED.
        """
        state = self._load()
        batch = state["batches"].get(attempt_id)
        if batch is not None:
            if batch["binding_id"] != binding.binding_id:
                return SendOutcome(
                    SendState.REFUSED, "attempt_unknown", attempt_id
                )
            if batch["state"] == "confirmed":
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
            for index in range(
                batch["parts_confirmed"], batch["parts_total"]
            ):
                pid = batch["part_attempt_ids"][index]
                entry = state["ledger"].get(pid)
                if entry is not None and entry["state"] in (
                    "uncertain",
                    "dispatched",
                ):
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
                self._stop_locked(state, binding.session_id, problem)
                self._save(state)
                return SendOutcome(
                    SendState.STOPPED, problem, attempt_id
                )
            outcome = self._evaluate_readback(
                binding, target_id, confirm_reason="reconciled"
            )
            if outcome is None:
                fresh = self._load()
                latch = fresh["stopped"].get(binding.session_id)
                if latch is not None:
                    return SendOutcome(
                        SendState.STOPPED, latch, attempt_id
                    )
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
                if live["state"] == "confirmed":
                    pass
                elif live["state"] == "uncertain":
                    live["state"] = "active"  # resumable remainder
            else:  # ambiguous: UNCERTAIN + session already stopped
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
            self._stop_locked(state, binding.session_id, problem)
            self._save(state)
            return SendOutcome(SendState.STOPPED, problem, attempt_id)
        # Search ONLY after the attempt's persisted pre-dispatch cursor:
        # an older identical own-message can never confirm this send.
        outcome = self._evaluate_readback(
            binding, attempt_id, confirm_reason="reconciled"
        )
        if outcome is not None:
            return outcome  # CONFIRMED(reconciled) or UNCERTAIN+STOPPED(ambiguous)
        fresh = self._load()
        latch = fresh["stopped"].get(binding.session_id)
        if latch is not None:
            return SendOutcome(SendState.STOPPED, latch, attempt_id)
        return SendOutcome(
            SendState.UNCERTAIN, "still_uncertain", attempt_id
        )

    def recover_inflight(self, session_id: str) -> list[str]:
        """After a SW restart: DISPATCHED-without-confirmation becomes
        UNCERTAIN (possibly sent), including its logical batch. Call
        before any new send."""
        state = self._load()
        recovered = []
        for entry in state["ledger"].values():
            if entry["session_id"] == session_id and entry["state"] == "dispatched":
                entry["state"] = "uncertain"
                entry["reason"] = "sw_restarted"
                recovered.append(entry["attempt_id"])
                self._audit(
                    state,
                    "send_uncertain",
                    session_id=session_id,
                    attempt_id=entry["attempt_id"],
                    reason="sw_restarted",
                )
        for batch in state["batches"].values():
            if batch["session_id"] != session_id or batch["state"] != "active":
                continue
            if any(pid in recovered for pid in batch["part_attempt_ids"]):
                batch["state"] = "uncertain"
                self._audit(
                    state,
                    "batch_uncertain",
                    session_id=session_id,
                    attempt_id=batch["attempt_id"],
                    reason="sw_restarted",
                )
        if recovered:
            self._save(state)
        return recovered


# ---------------------------------------------------------------------------
# MV3 extension JS skeletons (syntax-checked only; never installed here)
# ---------------------------------------------------------------------------

JS_MANIFEST = {
    "manifest_version": 3,
    "name": "Elaria Arena Link (mock skeleton — DO NOT INSTALL)",
    "version": "0.0.0",
    "description": "Scoped designated-tab transport skeleton for issue #220.",
    "permissions": ["scripting", "storage", "nativeMessaging"],
    "host_permissions": ["https://arena.ai/*"],
    "background": {"service_worker": "service_worker.js"},
}

JS_SERVICE_WORKER = """
// Skeleton only: structure for issue #220's proposal. Not run in Chrome.
// Contract: validate sender tab + binding on EVERY message; persist the
// attempt intent in chrome.storage.session BEFORE any click; a lost ack
// is UNCERTAIN (readback decides), never an automatic retry sound.
const KEY = "elaria-arena-link-v1";

async function loadState() {
  const got = await chrome.storage.session.get(KEY);
  return got[KEY] || { binding: null, stopped: null, ledger: {} };
}
async function saveState(state) {
  await chrome.storage.session.set({ [KEY]: state });
}
async function probeTab(tabId) {
  const results = await chrome.scripting.executeScript({
    target: { tabId },
    func: () => globalThis.__elariaAdapter.probe(),
  });
  return results && results[0] ? results[0].result : null;
}
async function inject(tabId, func, args) {
  const results = await chrome.scripting.executeScript({
    target: { tabId },
    func,
    args,
  });
  return results && results[0] ? results[0].result : null;
}
function senderIsBindingTab(sender, binding) {
  return Boolean(sender && sender.tab && binding && sender.tab.id === binding.tabId);
}
chrome.runtime.onMessage.addListener((msg, sender, sendResponse) => {
  (async () => {
    const state = await loadState();
    if (!msg || typeof msg.type !== "string") { sendResponse({ error: "bad_message" }); return; }
    if (msg.type === "stop") {
      state.stopped = "owner_stop";
      await saveState(state);
      sendResponse({ ok: true });
      return;
    }
    const binding = state.binding;
    if (!binding || !senderIsBindingTab(sender, binding)) {
      sendResponse({ error: "wrong_tab" });
      return;
    }
    if (state.stopped) { sendResponse({ error: state.stopped }); return; }
    if (msg.type === "probe") { sendResponse({ ok: true, result: await probeTab(binding.tabId) }); return; }
    if (msg.type === "read") {
      const result = await inject(binding.tabId, () => globalThis.__elariaAdapter.readMessages(window.__elariaCursor || 0), []);
      sendResponse({ ok: true, result });
      return;
    }
    sendResponse({ error: "unsupported" });
  })();
  return true;
});
"""

JS_CONTENT_ADAPTER = """
// Skeleton only: runs in the page's isolated world when injected via
// chrome.scripting. It must never read cookies/localStorage/tokens and
// never calls element.focus(): value is set via the native setter plus
// an input event, then the send button is clicked exactly once.
globalThis.__elariaAdapter = (() => {
  function findComposer() {
    return document.querySelector("textarea[data-elaria-composer]")
      || document.querySelector("form textarea")
      || null;
  }
  function findSendButton() {
    return document.querySelector("button[type=submit]")
      || document.querySelector("form button:last-of-type")
      || null;
  }
  function probe() {
    const login = Boolean(document.querySelector("input[type=password]"));
    return {
      origin: location.origin,
      path: location.pathname,
      loginWall: login,
      composerPresent: Boolean(findComposer()),
      sendPresent: Boolean(findSendButton()),
    };
  }
  function setComposerValue(el, text) {
    const proto = el.constructor && el.constructor.prototype;
    const setter = proto && Object.getOwnPropertyDescriptor(proto, "value");
    if (setter && setter.set) { setter.call(el, text); }
    else { el.value = text; }
    el.dispatchEvent(new InputEvent("input", { bubbles: true, data: text }));
  }
  function composeAndSend(text, attemptId) {
    const root = document.documentElement;
    const marker = "elaria-attempt-" + attemptId;
    if (root.getAttribute(marker) === "1") { return { clicked: false, reason: "duplicate_attempt_in_page" }; }
    const composer = findComposer();
    const button = findSendButton();
    if (!composer || !button) { return { clicked: false, reason: "composer_missing" }; }
    root.setAttribute(marker, "1");
    setComposerValue(composer, text);
    const draft = composer.isContentEditable ? composer.innerText : composer.value;
    if (draft !== text) { return { clicked: false, reason: "draft_mismatch" }; }
    button.click();
    return { clicked: true };
  }
  function readMessages(afterNodeId) {
    const nodes = Array.from(document.querySelectorAll("[data-message-node-id]"));
    return nodes
      .map((n) => ({ nodeId: Number(n.getAttribute("data-message-node-id")), text: n.textContent || "" }))
      .filter((m) => m.nodeId > afterNodeId)
      .slice(0, 50);
  }
  return { probe, composeAndSend, readMessages };
})();
"""


# ---------------------------------------------------------------------------
# Fixtures / builders
# ---------------------------------------------------------------------------


def make_page(clock, key="conv-main", origin=ARENA_ORIGIN, **kw) -> FakeArenaPage:
    page = FakeArenaPage(
        url=f"{origin}/chat/{key}", conversation_key=key, clock=clock, **kw
    )
    page.seed("assistant", "earlier reply")
    return page


@pytest.fixture
def world():
    clock = FakeClock()
    host = FakeBrowserHost(clock)
    page = make_page(clock)
    tab_id = host.open_tab(page)
    owner_page = make_page(clock, key="owner-other-tab")
    owner_tab = host.open_tab(owner_page)
    host.focus_tab(owner_tab)
    transport = ScopedTabTransport(host, clock)
    return clock, host, page, tab_id, owner_tab, transport


def designate(transport, tab_id, session="s1", key="conv-main", ttl=3600):
    out = transport.designate(
        session,
        tab_id,
        expected_origin=ARENA_ORIGIN,
        expected_conversation_key=key,
        ttl_seconds=ttl,
    )
    assert out.ok, out.reason
    return out.binding


def focus_snapshot(host):
    return host.user_focused_tab_id, host.window_focused


# ---------------------------------------------------------------------------
# Correct routing + focus invariant
# ---------------------------------------------------------------------------


def test_correct_routing_two_designated_tabs_no_cross_leak(world):
    clock, host, _page_a, tab_a, _owner_tab, transport = world
    page_b = make_page(clock, key="conv-b")
    tab_b = host.open_tab(page_b)
    # O #219 shape: exactly two tabs inside ONE coordinator session.
    bind_a = designate(transport, tab_a, session="coord", key="conv-main")
    bind_b = designate(transport, tab_b, session="coord", key="conv-b")
    assert transport.status("coord")["binding_count"] == 2
    out = transport.send(bind_a, "relay for A", attempt_id="att-a1")
    assert out.state is SendState.CONFIRMED
    texts_a = [m["text"] for m in transport.read(bind_a).messages]
    texts_b = [m["text"] for m in transport.read(bind_b).messages]
    assert "relay for A" in texts_a
    assert "relay for A" not in texts_b
    assert page_b.click_count == 0


def test_background_user_focus_unchanged_by_bind_read_send(world):
    _clock, host, _page, tab_id, _owner_tab, transport = world
    before = focus_snapshot(host)
    binding = designate(transport, tab_id)
    assert transport.read(binding).ok
    assert transport.send(binding, "hello", attempt_id="a1").state is (
        SendState.CONFIRMED
    )
    assert focus_snapshot(host) == before
    assert all(c[0] != "activate_tab" for c in host.calls)
    scripting_targets = {
        c[1] for c in host.calls if c[0] == "scripting"
    }
    assert scripting_targets == {tab_id}


def test_send_lands_once_with_readback_confirmation(world):
    _clock, _host, page, tab_id, _owner_tab, transport = world
    binding = designate(transport, tab_id)
    out = transport.send(binding, "exact text", attempt_id="a1")
    assert out.state is SendState.CONFIRMED
    assert out.message_node_id is not None
    assert page.click_count == 1
    own = [m for m in page.messages if m.role == "own"]
    assert [m.text for m in own] == ["exact text"]


# ---------------------------------------------------------------------------
# Binding identity: wrong tab / origin / conversation / stale page
# ---------------------------------------------------------------------------


def test_forged_binding_wrong_tab_stops_session(world):
    _clock, _host, _page, tab_id, owner_tab, transport = world
    binding = designate(transport, tab_id)
    forged = replace(binding, tab_id=owner_tab)
    out = transport.read(forged)
    assert not out.ok and out.reason == "wrong_tab"
    assert transport.status("s1")["state"] == "STOPPED"
    # Even the genuine binding object is now stopped (fail-dark).
    genuine_after = transport.read(binding)
    assert not genuine_after.ok and genuine_after.reason == "wrong_tab"


def test_origin_mismatch_stops_and_never_sends(world):
    _clock, _host, page, tab_id, _owner_tab, transport = world
    binding = designate(transport, tab_id)
    page.url = "https://evil.example/chat/conv-main"
    out = transport.send(binding, "must not send", attempt_id="a1")
    assert out.state is SendState.STOPPED
    assert out.reason == "origin_mismatch"
    assert page.click_count == 0


def test_conversation_navigation_mismatch_stops(world):
    clock, _host, page, tab_id, _owner_tab, transport = world
    binding = designate(transport, tab_id)
    page.navigate_spa(make_page(clock, key="conv-other"))
    out = transport.read(binding)
    assert not out.ok and out.reason == "conversation_mismatch"
    assert transport.status("s1")["state"] == "STOPPED"


def test_page_reload_stale_page_stops(world):
    _clock, _host, page, tab_id, _owner_tab, transport = world
    binding = designate(transport, tab_id)
    page.reload()
    out = transport.read(binding)
    assert not out.ok and out.reason == "stale_page"


def test_replaced_tab_document_stale_page_stops(world):
    clock, host, _page, tab_id, _owner_tab, transport = world
    binding = designate(transport, tab_id)
    fresh = make_page(clock, key="conv-main")
    host.replace_tab_document(tab_id, fresh)
    out = transport.read(binding)
    assert not out.ok and out.reason == "stale_page"
    assert fresh.click_count == 0


def test_closed_tab_tab_gone_stops(world):
    _clock, host, page, tab_id, _owner_tab, transport = world
    binding = designate(transport, tab_id)
    host.close_tab(tab_id)
    out = transport.send(binding, "nowhere", attempt_id="a1")
    assert out.state is SendState.STOPPED and out.reason == "tab_gone"
    assert page.click_count == 0


def test_discarded_tab_stops_without_waking_it(world):
    _clock, host, _page, tab_id, _owner_tab, transport = world
    binding = designate(transport, tab_id)
    host.discard_tab(tab_id)
    out = transport.read(binding)
    assert not out.ok and out.reason == "tab_discarded"
    assert host.tabs[tab_id].discarded is True  # never silently woken


def test_designate_refuses_wrong_origin_and_conversation(world):
    _clock, _host, _page, tab_id, _owner_tab, transport = world
    bad_origin = transport.designate(
        "sx",
        tab_id,
        expected_origin="https://evil.example",
        expected_conversation_key="conv-main",
        ttl_seconds=60,
    )
    assert not bad_origin.ok and bad_origin.reason == "origin_mismatch"
    bad_conv = transport.designate(
        "sy",
        tab_id,
        expected_origin=ARENA_ORIGIN,
        expected_conversation_key="conv-nope",
        ttl_seconds=60,
    )
    assert not bad_conv.ok and bad_conv.reason == "conversation_mismatch"


def test_second_designate_same_session_refused_binding_immutable(world):
    _clock, _host, _page, tab_id, _owner_tab, transport = world
    designate(transport, tab_id)
    again = transport.designate(
        "s1",
        tab_id,
        expected_origin=ARENA_ORIGIN,
        expected_conversation_key="conv-main",
        ttl_seconds=60,
    )
    assert not again.ok and again.reason == "binding_exists"


# ---------------------------------------------------------------------------
# Stop / expiry / hostile time values
# ---------------------------------------------------------------------------


def test_owner_stop_blocks_read_and_send(world):
    _clock, _host, page, tab_id, _owner_tab, transport = world
    binding = designate(transport, tab_id)
    transport.stop("s1")
    assert transport.status("s1")["state"] == "STOPPED"
    assert not transport.read(binding).ok
    out = transport.send(binding, "blocked", attempt_id="a1")
    assert out.state is SendState.STOPPED and out.reason == "owner_stop"
    assert page.click_count == 0


def test_stop_survives_service_worker_kill(world):
    clock, host, _page, tab_id, _owner_tab, transport = world
    binding = designate(transport, tab_id)
    transport.stop("s1")
    host.kill_service_worker()
    fresh = ScopedTabTransport(host, clock)
    assert fresh.status("s1")["state"] == "STOPPED"
    assert fresh.send(binding, "blocked", attempt_id="a1").state is (
        SendState.STOPPED
    )


def test_expiry_stops_session(world):
    clock, _host, page, tab_id, _owner_tab, transport = world
    binding = designate(transport, tab_id, ttl=60)
    clock.advance(61)
    assert transport.status("s1")["state"] == "EXPIRED"
    out = transport.send(binding, "too late", attempt_id="a1")
    assert out.state is SendState.STOPPED and out.reason == "session_expired"
    assert page.click_count == 0


@pytest.mark.parametrize("ttl", [0, -1, float("inf"), float("nan"), 10**9, "60"])
def test_hostile_ttl_rejected(world, ttl):
    _clock, _host, _page, tab_id, _owner_tab, transport = world
    with pytest.raises((TypeError, ValueError)):
        transport.designate(
            "s1",
            tab_id,
            expected_origin=ARENA_ORIGIN,
            expected_conversation_key="conv-main",
            ttl_seconds=ttl,
        )


@pytest.mark.parametrize("deadline", [0, -5, float("inf"), float("nan"), 600])
def test_hostile_deadline_rejected(world, deadline):
    _clock, _host, page, tab_id, _owner_tab, transport = world
    binding = designate(transport, tab_id)
    with pytest.raises((TypeError, ValueError)):
        transport.send(binding, "x", attempt_id="a1", deadline_seconds=deadline)
    assert page.click_count == 0


# ---------------------------------------------------------------------------
# Duplicates, lost acks, uncertain sends
# ---------------------------------------------------------------------------


def test_duplicate_attempt_after_confirm_never_reclicks(world):
    _clock, _host, page, tab_id, _owner_tab, transport = world
    binding = designate(transport, tab_id)
    first = transport.send(binding, "once", attempt_id="a1")
    assert first.state is SendState.CONFIRMED
    second = transport.send(binding, "once", attempt_id="a1")
    assert second.state is SendState.REFUSED
    assert second.reason == "duplicate_attempt"
    assert page.click_count == 1
    own = [m for m in page.messages if m.role == "own"]
    assert len(own) == 1


def test_same_attempt_different_text_refused(world):
    _clock, _host, page, tab_id, _owner_tab, transport = world
    binding = designate(transport, tab_id)
    assert transport.send(binding, "original", attempt_id="a1").state is (
        SendState.CONFIRMED
    )
    out = transport.send(binding, "tampered", attempt_id="a1")
    assert out.reason == "duplicate_attempt"
    assert page.click_count == 1


def test_lost_ack_reconciled_by_readback_single_click(world):
    _clock, _host, page, tab_id, _owner_tab, transport = world
    page.ack_behavior = "drop"
    binding = designate(transport, tab_id)
    out = transport.send(binding, "ack lost but landed", attempt_id="a1")
    assert out.state is SendState.CONFIRMED
    assert page.click_count == 1
    retry = transport.send(binding, "ack lost but landed", attempt_id="a1")
    assert retry.reason == "duplicate_attempt"
    assert page.click_count == 1


def test_silent_send_failure_uncertain_and_retry_blocked(world):
    _clock, _host, page, tab_id, _owner_tab, transport = world
    page.drop_send = True
    binding = designate(transport, tab_id)
    out = transport.send(binding, "did it land?", attempt_id="a1", deadline_seconds=2)
    assert out.state is SendState.UNCERTAIN
    assert out.reason == "readback_timeout"
    assert page.click_count == 1
    # No new send (even a fresh attempt) while one is unresolved.
    blocked = transport.send(binding, "next", attempt_id="a2", deadline_seconds=2)
    assert blocked.state is SendState.REFUSED
    assert blocked.reason == "uncertain_pending"
    # Reconcile honestly reports still-uncertain; nothing is re-clicked.
    rec = transport.reconcile(binding, "a1")
    assert rec.state is SendState.UNCERTAIN
    assert page.click_count == 1


def test_delayed_readback_uncertain_then_reconcile_confirms(world):
    clock, _host, page, tab_id, _owner_tab, transport = world
    page.send_delay_seconds = 30.0
    binding = designate(transport, tab_id)
    out = transport.send(binding, "slow landing", attempt_id="a1", deadline_seconds=2)
    assert out.state is SendState.UNCERTAIN
    clock.advance(31)
    rec = transport.reconcile(binding, "a1")
    assert rec.state is SendState.CONFIRMED
    assert page.click_count == 1


def test_stop_during_readback_never_confirms_without_evidence(world):
    _clock, _host, page, tab_id, _owner_tab, transport = world
    page.send_delay_seconds = 30.0
    binding = designate(transport, tab_id)
    reads = {"n": 0}

    def hook(_page):
        reads["n"] += 1
        if reads["n"] == 2:
            transport.stop("s1")

    page.read_hook = hook
    out = transport.send(binding, "stop mid poll", attempt_id="a1", deadline_seconds=20)
    assert out.state is SendState.UNCERTAIN
    assert transport.status("s1")["state"] == "STOPPED"


def test_refused_while_streaming_safe_to_retry_same_attempt(world):
    _clock, _host, page, tab_id, _owner_tab, transport = world
    page.streaming = True
    binding = designate(transport, tab_id)
    out = transport.send(binding, "wait for stream end", attempt_id="a1")
    assert out.state is SendState.REFUSED and out.reason == "streaming"
    assert page.click_count == 0
    page.streaming = False
    retry = transport.send(binding, "wait for stream end", attempt_id="a1")
    assert retry.state is SendState.CONFIRMED
    assert page.click_count == 1


def test_text_validation_refuses_before_dispatch(world):
    _clock, _host, page, tab_id, _owner_tab, transport = world
    binding = designate(transport, tab_id)
    for bad in ("", "   ", "bad\x00text"):
        out = transport.send(binding, bad, attempt_id=f"bad-{len(bad)}")
        assert out.state is SendState.REFUSED and out.reason == "text_rejected"
    too_long = transport.send(
        binding, "x" * (MAX_TOTAL_CHARS + 1), attempt_id="bad-toolong"
    )
    assert too_long.state is SendState.REFUSED
    assert too_long.reason == "text_too_long"
    assert page.click_count == 0


# ---------------------------------------------------------------------------
# Extension lifecycle failures
# ---------------------------------------------------------------------------


def test_extension_uninstalled_mid_session_stops(world):
    _clock, host, page, tab_id, _owner_tab, transport = world
    binding = designate(transport, tab_id)
    host.extension_installed = False
    out = transport.send(binding, "x", attempt_id="a1")
    assert out.state is SendState.STOPPED
    assert out.reason == "extension_unavailable"
    assert page.click_count == 0


def test_host_permission_revoked_mid_session_stops(world):
    _clock, host, _page, tab_id, _owner_tab, transport = world
    binding = designate(transport, tab_id)
    host.granted_origins.discard(ARENA_ORIGIN)
    out = transport.read(binding)
    assert not out.ok and out.reason == "host_permission_missing"
    assert transport.status("s1")["state"] == "STOPPED"


def test_designate_refused_when_extension_absent(world):
    _clock, host, _page, tab_id, _owner_tab, transport = world
    host.extension_installed = False
    out = transport.designate(
        "s1",
        tab_id,
        expected_origin=ARENA_ORIGIN,
        expected_conversation_key="conv-main",
        ttl_seconds=60,
    )
    assert not out.ok and out.reason == "extension_unavailable"


def test_login_wall_refuses_bind_and_stops_mid_session(world):
    _clock, _host, page, tab_id, _owner_tab, transport = world
    page.login_wall = True
    refused = transport.designate(
        "s1",
        tab_id,
        expected_origin=ARENA_ORIGIN,
        expected_conversation_key="conv-main",
        ttl_seconds=60,
    )
    assert not refused.ok and refused.reason == "login_wall"
    page.login_wall = False
    binding = designate(transport, tab_id)
    page.login_wall = True
    out = transport.send(binding, "must not send", attempt_id="a1")
    assert out.state is SendState.STOPPED and out.reason == "login_wall"
    assert page.click_count == 0


def test_composer_missing_refuses_bind_and_send(world):
    _clock, _host, page, tab_id, _owner_tab, transport = world
    page.composer_present = False
    refused = transport.designate(
        "s1",
        tab_id,
        expected_origin=ARENA_ORIGIN,
        expected_conversation_key="conv-main",
        ttl_seconds=60,
    )
    assert not refused.ok and refused.reason == "composer_missing"
    page.composer_present = True
    binding = designate(transport, tab_id)
    page.composer_present = False
    out = transport.send(binding, "x", attempt_id="a1")
    assert out.state is SendState.REFUSED and out.reason == "composer_missing"
    assert page.click_count == 0


def test_sw_kill_recovers_binding_and_marks_inflight_uncertain(world):
    clock, host, page, tab_id, _owner_tab, transport = world
    page.send_delay_seconds = 30.0
    binding = designate(transport, tab_id)
    # Simulate dispatch-then-SW-death: write the ledger the way send() does,
    # click once, then kill the worker before any readback.
    state = transport._load()
    entry = _Attempt(
        attempt_id="a1",
        session_id="s1",
        binding_id=binding.binding_id,
        text_hash=_text_hash("in flight"),
        state="dispatched",
        reason="dispatching",
    )
    state["ledger"]["a1"] = asdict(entry)
    transport._save(state)
    page.compose_and_send("in flight", "a1")
    host.kill_service_worker()
    fresh = ScopedTabTransport(host, clock)
    assert fresh.recover_inflight("s1") == ["a1"]
    blocked = fresh.send(binding, "second", attempt_id="a2", deadline_seconds=2)
    assert blocked.reason == "uncertain_pending"
    clock.advance(31)
    rec = fresh.reconcile(binding, "a1")
    assert rec.state is SendState.CONFIRMED
    assert page.click_count == 1


def test_browser_restart_invalidates_binding(world):
    clock, host, page, tab_id, _owner_tab, transport = world
    binding = designate(transport, tab_id)
    new_tabs = host.restart_browser([page])
    assert new_tabs[0] != tab_id
    fresh = ScopedTabTransport(host, clock)
    out = fresh.read(binding)
    assert not out.ok and out.reason == "binding_unknown"
    assert fresh.status("s1")["state"] in ("UNBOUND", "STOPPED")


# ---------------------------------------------------------------------------
# Reads: cursors, caps, truncation
# ---------------------------------------------------------------------------


def test_read_cursor_paging_and_truncation(world):
    _clock, _host, page, tab_id, _owner_tab, transport = world
    page.seed("assistant", "y" * (MAX_MESSAGE_CHARS + 5))
    binding = designate(transport, tab_id)
    first = transport.read(binding, after_node_id=0)
    assert first.ok and first.next_cursor >= 2
    big = [m for m in first.messages if m["truncated"]]
    assert big and len(big[0]["text"]) == MAX_MESSAGE_CHARS
    second = transport.read(binding, after_node_id=first.next_cursor)
    assert second.ok and second.messages == ()


def test_read_batch_cap_is_enforced(world):
    _clock, _host, page, tab_id, _owner_tab, transport = world
    for i in range(MAX_READ_BATCH + 10):
        page.seed("assistant", f"msg {i}")
    binding = designate(transport, tab_id)
    out = transport.read(binding, after_node_id=0)
    assert out.ok and len(out.messages) == MAX_READ_BATCH


# ---------------------------------------------------------------------------
# Privacy: no message content in audit/status
# ---------------------------------------------------------------------------


def test_no_message_text_in_audit_or_status(world):
    _clock, _host, page, tab_id, _owner_tab, transport = world
    canary = "CANARY-SECRET-TEXT-220"
    binding = designate(transport, tab_id)
    assert transport.send(binding, canary, attempt_id="a1").state is (
        SendState.CONFIRMED
    )
    page.seed("assistant", canary + " reply")
    assert transport.read(binding).ok
    blob = json.dumps(transport.audit_log()) + json.dumps(transport.status("s1"))
    assert canary not in blob
    assert _text_hash(canary)[:16] in blob  # hash prefix is the only trace


# ---------------------------------------------------------------------------
# Review #222 regressions: readback identity, forged expiry, concurrency
# ---------------------------------------------------------------------------


def test_reconcile_ignores_older_identical_message(world):
    # Exact reviewer repro: an OLD own-message with the same text must not
    # confirm a newer send that silently never landed.
    _clock, _host, page, tab_id, _owner_tab, transport = world
    page.seed("own", "same text X")
    page.drop_send = True
    binding = designate(transport, tab_id)
    out = transport.send(
        binding, "same text X", attempt_id="a1", deadline_seconds=2
    )
    assert out.state is SendState.UNCERTAIN
    rec = transport.reconcile(binding, "a1")
    assert rec.state is SendState.UNCERTAIN
    assert rec.reason == "still_uncertain"
    assert page.click_count == 1  # our click happened once, landed never
    own = [m for m in page.messages if m.role == "own"]
    assert len(own) == 1  # only the pre-existing old message


def test_forged_extended_expiry_rejected_against_stored_binding(world):
    _clock, _host, page, tab_id, _owner_tab, transport = world
    binding = designate(transport, tab_id, ttl=2)
    _clock.advance(3)  # genuine expiry now passed
    forged = replace(binding, expires_at=_clock.now() + 100)
    out = transport.send(forged, "must not send", attempt_id="a1")
    assert out.state is SendState.STOPPED
    assert out.reason == "wrong_tab"
    assert page.click_count == 0
    assert transport.status("s1")["state"] == "STOPPED"
    genuine = transport.read(binding)
    assert not genuine.ok  # stored expiry/latch enforced, never the presented copy


def test_manual_same_text_candidate_ambiguous_stops_session(world):
    # Our delayed send never lands (drop), the owner manually sends the
    # same text: DOM readback cannot attribute that node to us.
    _clock, _host, page, tab_id, _owner_tab, transport = world
    page.drop_send = True
    binding = designate(transport, tab_id)
    out = transport.send(binding, "ambiguous", attempt_id="a1", deadline_seconds=2)
    assert out.state is SendState.UNCERTAIN
    page.simulate_user_send("ambiguous")
    rec = transport.reconcile(binding, "a1")
    assert rec.state is SendState.UNCERTAIN
    assert rec.reason == "ambiguous_readback"
    assert transport.status("s1")["state"] == "STOPPED"
    assert transport.status("s1")["reason"] == "ambiguous_identity"


def test_concurrent_manual_and_delayed_same_text_ambiguous(world):
    _clock, _host, page, tab_id, _owner_tab, transport = world
    page.send_delay_seconds = 30.0
    binding = designate(transport, tab_id)
    out = transport.send(binding, "both", attempt_id="a1", deadline_seconds=2)
    assert out.state is SendState.UNCERTAIN
    page.simulate_user_send("both")  # manual copy lands immediately after cursor
    _clock.advance(31)  # our delayed copy lands too: two candidates
    rec = transport.reconcile(binding, "a1")
    assert rec.state is SendState.UNCERTAIN
    assert rec.reason == "ambiguous_readback"
    assert transport.status("s1")["reason"] == "ambiguous_identity"


def test_lost_ack_with_dropped_send_stays_uncertain(world):
    _clock, _host, page, tab_id, _owner_tab, transport = world
    page.ack_behavior = "drop"
    page.drop_send = True
    binding = designate(transport, tab_id)
    out = transport.send(binding, "ghost", attempt_id="a1")
    assert out.state is SendState.UNCERTAIN
    assert page.click_count == 1
    rec = transport.reconcile(binding, "a1")
    assert rec.state is SendState.UNCERTAIN
    retry = transport.send(binding, "ghost", attempt_id="a1")
    assert retry.state is SendState.REFUSED
    assert retry.reason == "duplicate_attempt"
    assert page.click_count == 1


def test_reentrant_concurrent_send_refused_in_progress(world):
    _clock, _host, page, tab_id, _owner_tab, transport = world
    binding = designate(transport, tab_id)
    captured: dict = {}

    def hook(_page):
        if "out" not in captured:
            captured["out"] = transport.send(
                binding, "concurrent", attempt_id="a2"
            )

    page.read_hook = hook
    out = transport.send(binding, "first", attempt_id="a1")
    assert out.state is SendState.CONFIRMED
    rival = captured["out"]
    assert rival.state is SendState.REFUSED
    assert rival.reason == "send_in_progress"
    assert page.click_count == 1


def test_stop_landing_before_dispatch_blocks_click(world):
    # Stop arrives during the pre-dispatch revalidation probe: the attempt
    # is proven pre-click (REFUSED in the ledger) and the session stops.
    _clock, host, page, tab_id, _owner_tab, transport = world
    binding = designate(transport, tab_id)
    original = host.scripting_execute
    probes = {"n": 0}

    def wrapped(tab_id_, func, args=()):
        if func == "probe":
            probes["n"] += 1
            if probes["n"] == 3:  # preflight validate=1, send validate=2, pre-cursor=3
                transport.stop("s1")
        return original(tab_id_, func, args)

    host.scripting_execute = wrapped
    try:
        out = transport.send(binding, "blocked at dispatch", attempt_id="a1")
    finally:
        host.scripting_execute = original
    assert out.state is SendState.STOPPED
    assert out.reason == "owner_stop"
    assert page.click_count == 0
    assert transport.status("s1")["attempts"]["refused"] == 1


def test_session_wide_stop_and_uncertainty_cover_both_tabs(world):
    _clock, host, page_a, tab_a, _owner_tab, transport = world
    page_b = make_page(_clock, key="conv-b")
    tab_b = host.open_tab(page_b)
    bind_a = designate(transport, tab_a, session="coord", key="conv-main")
    bind_b = designate(transport, tab_b, session="coord", key="conv-b")
    page_a.drop_send = True
    stuck = transport.send(
        bind_a, "stuck in A", attempt_id="a1", deadline_seconds=2
    )
    assert stuck.state is SendState.UNCERTAIN
    blocked = transport.send(bind_b, "must wait", attempt_id="b1")
    assert blocked.state is SendState.REFUSED
    assert blocked.reason == "uncertain_pending"  # session-wide, not per-tab
    assert page_b.click_count == 0
    transport.stop("coord")
    assert not transport.read(bind_b).ok
    assert transport.status("coord")["state"] == "STOPPED"


# ---------------------------------------------------------------------------
# Ordered portions: long multiline/Unicode messages, draft verification
# ---------------------------------------------------------------------------

LONG_TEXT = (
    "Héllo wörld — ünïcode ✓ 🚀\n"
    "これはテストです。日本語のテキスト。\n"
    "Combining: e\u0301 a\u0308 o\u0303 and tabs\tinside\n"
    "Ωμέγα αλφα βήτα γάμμα δέλτα έψιλον ζήτα ήτα θήτα.\n"
) * 40  # ~4.6k chars, newline-terminated lines


def test_split_portions_exact_assembly_and_astral_safety():
    tricky = "a" * (PORTION_CHARS - 1) + "🚀" + "b" * 10
    parts = _split_portions(tricky)
    assert "".join(parts) == tricky
    assert all(len(p) <= PORTION_CHARS for p in parts)
    assert parts[0].endswith("🚀")  # astral char never halved
    lines = _split_portions(LONG_TEXT)
    assert "".join(lines) == LONG_TEXT
    assert all(p.endswith("\n") for p in lines[:-1])
    assert len(lines) >= 3


def test_long_message_sent_in_ordered_confirmed_portions(world):
    _clock, _host, page, tab_id, _owner_tab, transport = world
    binding = designate(transport, tab_id)
    out = transport.send(
        binding, LONG_TEXT, attempt_id="long1", portion_consent=True
    )
    assert out.state is SendState.CONFIRMED
    assert out.parts_total >= 3
    assert out.parts_confirmed == out.parts_total
    own_texts = [m.text for m in page.messages if m.role == "own"]
    assert "".join(own_texts) == LONG_TEXT  # exact multiline/Unicode fidelity
    assert page.click_count == out.parts_total


def test_uncertain_portion_stops_long_send_without_retry(world):
    _clock, _host, page, tab_id, _owner_tab, transport = world
    binding = designate(transport, tab_id)

    def hook(p):
        if any(m.role == "own" for m in p.messages):
            p.drop_send = True  # portion 2 will silently not land

    page.read_hook = hook
    out = transport.send(
        binding,
        LONG_TEXT,
        attempt_id="long1",
        deadline_seconds=2,
        portion_consent=True,
    )
    assert out.state is SendState.UNCERTAIN
    assert out.parts_confirmed == 1
    assert out.parts_total >= 3
    assert page.click_count == 2  # portion 3 was never attempted
    own = [m for m in page.messages if m.role == "own"]
    assert len(own) == 1
    status = transport.batch_status("long1")
    assert status["state"] == "uncertain" and status["complete"] is False
    retry = transport.send(
        binding, LONG_TEXT, attempt_id="long1", portion_consent=True
    )
    assert retry.state is SendState.REFUSED  # batch intent already consumed
    assert page.click_count == 2


def test_stop_during_portion_readback_halts_without_confirming(world):
    # Stop lands during portion 2's readback scan: incomplete scan beats
    # candidate evidence, portion 2 stays UNCERTAIN, portion 3 never sent.
    _clock, _host, page, tab_id, _owner_tab, transport = world
    binding = designate(transport, tab_id)

    def hook(p):
        if sum(1 for m in p.messages if m.role == "own") >= 2:
            transport.stop("s1")

    page.read_hook = hook
    out = transport.send(
        binding, LONG_TEXT, attempt_id="long1", portion_consent=True
    )
    assert out.state is SendState.UNCERTAIN
    assert out.reason == "stopped_during_readback"
    assert out.parts_confirmed == 1
    assert page.click_count == 2  # portion 3 was never attempted
    assert transport.status("s1")["state"] == "STOPPED"


def test_draft_mismatch_refused_pre_click_then_safe_retry(world):
    _clock, _host, page, tab_id, _owner_tab, transport = world
    page.corrupt_draft = True
    binding = designate(transport, tab_id)
    out = transport.send(binding, "verify the draft", attempt_id="a1")
    assert out.state is SendState.REFUSED
    assert out.reason == "draft_mismatch"
    assert page.click_count == 0
    page.corrupt_draft = False
    retry = transport.send(binding, "verify the draft", attempt_id="a1")
    assert retry.state is SendState.CONFIRMED  # REFUSED is proven pre-click
    assert page.click_count == 1


def test_short_unicode_message_roundtrips_exactly(world):
    _clock, _host, page, tab_id, _owner_tab, transport = world
    binding = designate(transport, tab_id)
    text = "héllo 🚀\nsecond líne\twith tab — ünïcode e\u0301"
    out = transport.send(binding, text, attempt_id="u1")
    assert out.state is SendState.CONFIRMED
    assert out.parts_total == 1
    own = [m.text for m in page.messages if m.role == "own"]
    assert own == [text]


# ---------------------------------------------------------------------------
# Review #222 round 2: portion preflight, scan precedence, logical batches
# ---------------------------------------------------------------------------


def test_whitespace_only_portion_preserved_exact(world):
    # Reviewer repro: a whitespace-only internal portion is exact content,
    # never a reason to partially deliver then refuse.
    _clock, _host, page, tab_id, _owner_tab, transport = world
    text = "a" * 2000 + " " * 2000 + "b"
    binding = designate(transport, tab_id)
    out = transport.send(binding, text, attempt_id="ws1", portion_consent=True)
    assert out.state is SendState.CONFIRMED
    assert out.parts_total == 3 and out.parts_confirmed == 3
    own = [m.text for m in page.messages if m.role == "own"]
    assert "".join(own) == text
    # Preflight: a control byte in a LATER portion refuses before any click.
    bad = "a" * 2000 + "\x00" + "b" * 10
    refused = transport.send(
        binding, bad, attempt_id="badlater", portion_consent=True
    )
    assert refused.state is SendState.REFUSED
    assert refused.reason == "text_rejected"
    assert page.click_count == 3


def test_portions_require_explicit_consent(world):
    _clock, _host, page, tab_id, _owner_tab, transport = world
    binding = designate(transport, tab_id)
    refused = transport.send(binding, LONG_TEXT, attempt_id="long1")
    assert refused.state is SendState.REFUSED
    assert refused.reason == "portion_consent_required"
    assert refused.parts_total >= 3
    assert page.click_count == 0
    assert transport.batch_status("long1")["known"] is False
    out = transport.send(
        binding, LONG_TEXT, attempt_id="long1", portion_consent=True
    )
    assert out.state is SendState.CONFIRMED


def test_logical_batch_id_binds_exact_content(world):
    # Reviewer repro: per-part ids alone let the same logical id confirm
    # two different messages. The logical batch is reserved first.
    _clock, _host, page, tab_id, _owner_tab, transport = world
    binding = designate(transport, tab_id)
    msg = "a" * 2001
    out = transport.send(binding, msg, attempt_id="batch", portion_consent=True)
    assert out.state is SendState.CONFIRMED
    assert out.parts_total == 2
    assert page.click_count == 2
    changed = transport.send(binding, "hi", attempt_id="batch")
    assert changed.state is SendState.REFUSED
    assert changed.reason == "duplicate_attempt"
    assert page.click_count == 2
    replay = transport.send(binding, msg, attempt_id="batch", portion_consent=True)
    assert replay.state is SendState.REFUSED
    assert replay.reason == "duplicate_attempt"
    assert page.click_count == 2


def test_stop_during_first_readback_scan_never_confirms(world):
    # Stop lands inside the first scan read (message already landed):
    # the scan is incomplete, so candidate evidence must not confirm.
    _clock, _host, page, tab_id, _owner_tab, transport = world
    binding = designate(transport, tab_id)
    page.read_hook = lambda _p: transport.stop("s1")
    out = transport.send(binding, "landed but unconfirmed", attempt_id="a1")
    assert out.state is SendState.UNCERTAIN
    assert out.reason == "stopped_during_readback"
    assert transport.status("s1")["state"] == "STOPPED"
    assert page.click_count == 1
    assert len([m for m in page.messages if m.role == "own"]) == 1


def test_batch_crash_between_portions_resumes_without_resend(world):
    _clock, host, page, tab_id, _owner_tab, transport = world
    binding = designate(transport, tab_id)
    original = transport._send_one
    calls = {"n": 0}

    def flaky(binding_, text, *, attempt_id, deadline_seconds):
        result = original(
            binding_, text, attempt_id=attempt_id, deadline_seconds=deadline_seconds
        )
        calls["n"] += 1
        if calls["n"] == 1:
            raise RuntimeError("simulated service-worker death between portions")
        return result

    transport._send_one = flaky
    with pytest.raises(RuntimeError):
        transport.send(
            binding, LONG_TEXT, attempt_id="long1", portion_consent=True
        )
    assert page.click_count == 1  # portion 1 landed before the crash
    fresh = ScopedTabTransport(host, _clock)
    assert fresh.recover_inflight("s1") == []
    crashed = fresh.batch_status("long1")
    assert crashed["state"] == "active" and crashed["complete"] is False
    assert crashed["parts_confirmed"] == 0  # counter lagged the part ledger
    out = fresh.send(binding, LONG_TEXT, attempt_id="long1", portion_consent=True)
    assert out.state is SendState.CONFIRMED
    assert out.parts_confirmed == out.parts_total
    assert page.click_count == out.parts_total  # portion 1 never re-clicked
    own = [m.text for m in page.messages if m.role == "own"]
    assert "".join(own) == LONG_TEXT


def test_batch_crash_during_portion_recovers_and_resumes(world):
    _clock, host, page, tab_id, _owner_tab, transport = world
    binding = designate(transport, tab_id)
    fired = {"once": False}

    def hook(_p):
        if not fired["once"]:
            fired["once"] = True
            raise RuntimeError("service-worker death during portion readback")

    page.read_hook = hook
    with pytest.raises(RuntimeError):
        transport.send(
            binding, LONG_TEXT, attempt_id="long1", portion_consent=True
        )
    page.read_hook = None
    fresh = ScopedTabTransport(host, _clock)
    assert fresh.recover_inflight("s1") == ["long1-p0"]
    status = fresh.batch_status("long1")
    assert status["state"] == "uncertain" and status["complete"] is False
    rec = fresh.reconcile(binding, "long1")
    assert rec.state is SendState.CONFIRMED
    assert rec.parts_confirmed == 1 and rec.parts_total >= 3
    assert fresh.batch_status("long1")["complete"] is False  # 1 of 3 only
    out = fresh.send(binding, LONG_TEXT, attempt_id="long1", portion_consent=True)
    assert out.state is SendState.CONFIRMED
    assert fresh.batch_status("long1")["complete"] is True
    assert page.click_count == out.parts_total
    own = [m.text for m in page.messages if m.role == "own"]
    assert "".join(own) == LONG_TEXT


def test_premature_reply_does_not_complete_batch(world):
    # Real-chat hazard: the other AI may reply after portion 1. That reply
    # is data about an INCOMPLETE batch; completion is batch_status only.
    _clock, _host, page, tab_id, _owner_tab, transport = world
    binding = designate(transport, tab_id)
    captured: dict = {}

    def hook(p):
        owns = [m for m in p.messages if m.role == "own"]
        if len(owns) >= 1 and "status" not in captured:
            p.seed("assistant", "premature reply")
            captured["status"] = transport.batch_status("long1")

    page.read_hook = hook
    out = transport.send(
        binding, LONG_TEXT, attempt_id="long1", portion_consent=True
    )
    assert out.state is SendState.CONFIRMED
    mid = captured["status"]
    assert mid["complete"] is False and mid["parts_total"] >= 3
    assert transport.batch_status("long1")["complete"] is True
    own = [m.text for m in page.messages if m.role == "own"]
    assert "".join(own) == LONG_TEXT
    assistant_texts = [m.text for m in page.messages if m.role == "assistant"]
    assert "premature reply" in assistant_texts


def test_batch_status_unknown_attempt(world):
    _clock, _host, _page, _tab_id, _owner_tab, transport = world
    status = transport.batch_status("never-seen")
    assert status["known"] is False and status["complete"] is False


# ---------------------------------------------------------------------------
# JS skeleton checks (syntax only; behavioral proof requires a real browser)
# ---------------------------------------------------------------------------


def test_manifest_is_least_privilege():
    assert JS_MANIFEST["manifest_version"] == 3
    assert set(JS_MANIFEST["permissions"]) <= {"scripting", "storage", "nativeMessaging"}
    assert JS_MANIFEST["host_permissions"] == ["https://arena.ai/*"]
    blob = json.dumps(JS_MANIFEST)
    for forbidden in ("<all_urls>", "cookies", '"tabs"'):
        assert forbidden not in blob
    json.loads(json.dumps(JS_MANIFEST))  # serializable, parseable


def test_js_skeletons_parse_with_node(tmp_path):
    node = shutil.which("node")
    if node is None:
        pytest.skip("node unavailable: JS skeleton syntax not checked")
    for name, source in (
        ("service_worker.js", JS_SERVICE_WORKER),
        ("content_adapter.js", JS_CONTENT_ADAPTER),
    ):
        target = tmp_path / name
        target.write_text(source, encoding="utf-8")
        proc = subprocess.run(
            [node, "--check", str(target)],
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
        assert proc.returncode == 0, proc.stderr


def test_content_adapter_skeleton_never_focuses_or_reads_storage():
    # Static guard on the skeleton we hand to reviewers: the design rule
    # is "no focus(), no localStorage/sessionStorage/cookie reads".
    # Compare code only (comments documenting the rule may name them).
    code_only = "\n".join(
        line
        for line in JS_CONTENT_ADAPTER.splitlines()
        if not line.strip().startswith("//")
    )
    for forbidden in (".focus(", "localStorage", "sessionStorage", "document.cookie"):
        assert forbidden not in code_only


# ---------------------------------------------------------------------------
# Real-browser pilot probe (honest skip in this sandbox)
# ---------------------------------------------------------------------------


def test_real_chrome_pilot_probe():
    """Browser PRESENCE probe only. It never executes a pilot — not when
    Chrome is absent, and not when Chrome plus owner opt-in are present.
    No pilot harness exists in this lane; `ELARIA_BROWSER_PILOT` is
    deliberately ignored below. See the RPT-Z-220 report §8 for the
    manual owner-supervised pilot steps this probe does not perform.
    """
    chrome = shutil.which("google-chrome") or shutil.which("chromium")
    if chrome is None:
        pytest.skip(
            "no Chrome/Chromium on PATH in this environment; "
            "presence probe only — it never executes a pilot (RPT-Z-220 §8)"
        )
    pytest.skip(
        f"Chrome found at {chrome}; presence probe only — this test "
        "never executes a pilot, with or without ELARIA_BROWSER_PILOT=1"
    )
