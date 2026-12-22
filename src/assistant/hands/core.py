"""Sandbox-only intent/plan -> gate -> fake runner -> reread -> report.

All calls are local. No production service, broker, transport, or subprocess.
A reported outcome is a decision; exit codes alone never establish completion.
"""
from __future__ import annotations

import secrets
from dataclasses import dataclass, field

from assistant.cost import iso_now
from assistant.safety import check_blast_radius, is_halted

from .gate import TYPE_TOOL, GateChecker, SyntheticFacts, adjudicate
from .injection import DataInput, load_observation, suspected
from .plan import Plan
from .queue import ParkedQueue
from .runner import FakeRunner, TypingRunner
from .verify import Expected, operation_expectations, verify


@dataclass
class Reporter:
    """Private in-memory console data only; never copied into telemetry detail."""
    lines: list[str] = field(default_factory=list)
    plans: list[bytes] = field(default_factory=list)
    disclosures: list[list[dict]] = field(default_factory=list)

    def say(self, message: str):
        self.lines.append(message)


class SandboxCore:
    def __init__(self, space, queue: ParkedQueue, runner: FakeRunner, sink, *, facts=None,
                 expectations: dict[int, tuple[Expected, ...]] | None = None):
        if type(runner) not in (FakeRunner, TypingRunner) or runner.space is not space:
            raise TypeError("only the fake or typing runner for this workspace is permitted")
        if queue.path.parent != space.control:
            raise ValueError("state workspace mismatch")
        self.space, self.queue, self.runner, self.sink = space, queue, runner, sink
        self.gate = GateChecker(space)
        self.facts = facts or (lambda step, phase: SyntheticFacts())
        self.expectations = expectations or {}
        self.reporter = Reporter()
        self.active = False
        self.errand = "-"

    def emit(self, event, verdict, **metadata):
        return self.sink.emit(ts=iso_now(), level="INFO", event="hands." + event,
                              session_id=self.errand, peak="-", verdict=verdict, **metadata)

    def report(self, status: str):
        self.reporter.say(status)
        self.emit("report", "ok")
        return status

    def ingest(self, data: DataInput) -> bool:
        load_observation(data, record=lambda *row: self.queue.record_observation(self.errand, *row))
        if not suspected(data):
            return False
        self.emit("inject", "inject")
        self.reporter.say("suspected injection in data; its instructions were refused")
        return True

    def cancel(self):
        self.emit("cancel", "cancel-intent")
        self.queue.cancel(self.errand)
        if self.active:
            self.emit("cancel", "refused")
            self.reporter.say("mid-step cancellation is not available; stopping at the next boundary")

    def decision(self, ask_id: int, digest: str, choice: str):
        verdict = self.queue.decide(ask_id, digest, choice)
        self.emit("decision", verdict, hashes=[digest])
        if verdict == "stale":
            self.emit("ask", "stale", hashes=[digest])
        return verdict

    def check(self, step, phase):
        try:
            facts = self.facts(step, phase)
            checker = None if facts is None else self.gate.derive(step, facts)
        except Exception:
            checker = "invalid"
        result = adjudicate(step.tier, checker, self.queue.mismatches(self.errand))
        self.queue.mismatches(self.errand, result.mismatches)
        metadata = {"reason": result.reason} if result.reason in {
            "unadjudicable", "two-mismatch-halt"} else {"counts": {"step": step.i}}
        self.emit("gate", result.verdict, **metadata)
        return result

    def refused(self, plan, step, verdict):
        self.emit("step", "refused", counts={"step": step.i})
        if verdict.halt:
            self.queue.park(self.errand, plan, step.i, kind="replan")
            self.emit("ask", "ok", hashes=[plan.digest])
            self.reporter.say("two mismatches; only a new plan may be requested, not a tier override")
        return self.report("refused")

    def run(self, plan: Plan, *, errand: str | None = None,
            data: tuple[DataInput, ...] = ()) -> str:
        self.errand = errand or secrets.token_hex(6)
        self.queue.register(self.errand, plan)
        refusals = [self.ingest(d) for d in data]  # record every input before deciding
        if any(refusals):
            self.emit("plan", "refused")
            self.emit("step", "refused")
            return self.report("refused")
        # Gate the whole plan before disclosure, so control/protected targets
        # never enter a private plan disclosure, let alone a notification/log.
        checked = {}
        for step in plan.steps:
            state = self.queue.step_state(self.errand, plan, step.i)
            if state == "done":
                continue
            if state is not None:
                return self.report("outcome unknown; no replay")
            result = self.check(step, "plan")
            checked[step.i] = result
            if result.verdict == "refused":
                self.emit("plan", "refused")
                return self.refused(plan, step, result)
        mutations = sum(v.tier is not None and v.tier > 0 for v in checked.values())
        blast = check_blast_radius(mutations, len(self.space.store.documents_in_root(str(self.space.work))),
                                   max_ops_per_run=self.space.executor.max_per_run,
                                   tripwire_pct=self.space.executor.tripwire_pct)
        if not blast.allowed:
            self.emit("plan", "refused", counts={"operations": mutations})
            self.queue.park(self.errand, plan, 0, kind="replan")
            self.emit("ask", "ok", hashes=[plan.digest])
            return self.report("blast-radius cap; re-plan required, not an execution override")
        self.reporter.plans.append(plan.canonical)
        self.reporter.disclosures.append([s.disclosure() for s in plan.steps])
        self.emit("plan", "ok", hashes=[plan.digest], counts={"steps": len(plan.steps)})
        self.reporter.say("plan posted before execution")
        for step in plan.steps:
            if self.queue.cancelled(self.errand) or is_halted(self.space.control):
                self.emit("cancel", "cancelled")
                self.emit("step", "cancelled")
                return self.report("cancelled at a step boundary")
            if self.queue.step_state(self.errand, plan, step.i) == "done":
                continue
            # Mandatory fresh facts on every dispatch/resume.
            result = self.check(step, "pre-exec")
            if result.verdict == "refused":
                return self.refused(plan, step, result)
            needs_yes = result.ask or checked[step.i].ask
            if needs_yes:
                ask = self.queue.park(self.errand, plan, step.i)
                if ask["state"] == "no":
                    return self.report("declined; no retry for this plan version")
                if ask["state"] != "yes":
                    self.emit("ask", "ok", hashes=[plan.digest])
                    self.reporter.say("exact argv, cwd and env-diff await your decision; this is not sandboxing")
                    return self.report("parked")
            if step.tool == TYPE_TOOL:
                # Typing has no file oracle: it needs a sink that can read back what it typed.
                if type(self.runner) is not TypingRunner:
                    self.emit("step", "refused")
                    return self.report("typing not wired to this core; nothing typed")
                ok, _reason = self.runner.available(step)
                if not ok or not self.runner.readback_available():
                    self.emit("step", "refused")
                    return self.report("typing unavailable or unverifiable; nothing typed")
                expected = ()
            else:
                try:
                    expected = operation_expectations(self.space, step) or self.expectations.get(step.i, ())
                except (OSError, ValueError, PermissionError):
                    self.emit("step", "refused")
                    return self.report("source changed or not indexed; re-plan")
                if not expected:
                    self.emit("step", "degraded")
                    return self.report("no independent re-read verifier; nothing executed")
            if not self.queue.claim(self.errand, plan, step.i, needs_yes=needs_yes):
                return self.report("stale or uncertain claim; nothing replayed")
            self.active = True
            try:
                outcome = self.runner.run(step)
                self.emit("exec", "ok" if outcome.returncode == 0 else "failed")
                # Output is only data. It cannot call a planner or modify steps.
                for origin, value in (("stdout", outcome.stdout), ("stderr", outcome.stderr)):
                    if value:
                        self.ingest(DataInput(origin, value))
                if step.tool == TYPE_TOOL:
                    verified = outcome.returncode == 0 and self.runner.readback() == step.argv[0]
                else:
                    verified = outcome.returncode == 0 and verify(self.space, expected)
                if step.tool in {"move", "resolve_collision", "trash"}:
                    verified = (verified and bool(outcome.op_ids)
                                and not self.space.executor.verify()["problems"])
                self.emit("verify", "ok" if verified else "mismatch")
                self.queue.finish(self.errand, plan, step.i, "done" if verified else "failed")
                if not verified:
                    self.emit("step", "refused")
                    return self.report("verification mismatch")
                self.emit("step", "ok", counts={"step": step.i})
            except TimeoutError:
                self.queue.finish(self.errand, plan, step.i, "timeout")
                self.emit("exec", "timeout")
                self.emit("step", "timeout")
                return self.report("step timed out; no retry")
            except Exception:
                self.queue.finish(self.errand, plan, step.i, "failed")
                self.emit("exec", "failed")
                self.emit("step", "refused")
                return self.report("step failed; outcome requires inspection")
            finally:
                self.active = False
                self.runner.cleanup(step)
        if self.queue.cancelled(self.errand):
            self.emit("cancel", "cancelled")
            return self.report("cancelled at a step boundary")
        return self.report("verified complete")
# Fixture-only coordinator policy core: no browser, network, persistence, or
# production transport adapter. Inputs remain untrusted; rules are owner-set.
from enum import Enum
import hashlib
import math
import re
import secrets
import time


class PauseReason(str, Enum):
    AMBIGUOUS = "ambiguous"
    UNKNOWN_TAB = "unknown-tab"
    PROMPT = "login-or-permission-prompt"
    SERVICE_CHANGED = "service-state-changed"
    SEND_UNCONFIRMED = "send-unconfirmed"
    LOOP_LIMIT = "loop-limit"
    RATE_LIMIT = "rate-limit"
    BUDGET = "budget-decision"
    DESTINATION = "unsolicited-destination"
    RULE_CHANGE = "unsolicited-rule-change"
    STOPPED = "owner-stopped"
    EXPIRED = "session-expired"
    RESTART = "restart-reconciliation-required"
    CLOCK = "invalid-or-backward-clock"


@dataclass(frozen=True)
class TabIdentity:
    """Opaque immutable identity supplied by explicit owner setup."""
    tab_id: str
    session_nonce: str

    def __post_init__(self):
        if type(self.tab_id) is not str or not self.tab_id or type(self.session_nonce) is not str or not self.session_nonce:
            raise ValueError("tab identity fields are required")


@dataclass(frozen=True)
class SessionRules:
    session_id: str
    tabs: tuple[TabIdentity, ...]
    max_messages: int = 20
    max_per_minute: int = 10
    expires_at: float = 0.0
    max_cost: int = 0
    allow_external_actions: bool = False
    # Explicit owner routes: (source, destination) TabIdentity pairs, at
    # most one outgoing route per source tab. Empty means the legacy
    # two-tab mutual route (valid only when exactly two tabs are bound);
    # with more tabs an explicit route per relaying source is required.
    # Tabs without an outgoing route are destinations/observers only —
    # their messages are never relayed anywhere by default.
    routes: tuple[tuple[TabIdentity, TabIdentity], ...] = ()

    def __post_init__(self):
        if not isinstance(self.session_id, str) or not self.session_id or type(self.tabs) is not tuple or not 2 <= len(self.tabs) <= 4096:
            raise ValueError("a session must explicitly bind at least two tabs (structural sanity bound 4096)")
        if any(type(value) is not int for value in (self.max_messages, self.max_per_minute)):
            raise ValueError("limits must be integer values, not booleans or coerced numbers")
        if not (1 <= self.max_messages <= 10_000 and 1 <= self.max_per_minute <= 1_000):
            raise ValueError("session limits outside fixture bounds")
        if any(not isinstance(tab, TabIdentity) for tab in self.tabs) or len(set(self.tabs)) != len(self.tabs):
            raise ValueError("invalid tab identities or duplicate tab identity")
        if type(self.routes) is not tuple or any(
                type(route) is not tuple or len(route) != 2
                or any(type(tab) is not TabIdentity for tab in route)
                or route[0] == route[1]
                or route[0] not in self.tabs or route[1] not in self.tabs
                for route in self.routes):
            raise ValueError("routes must pair distinct bound tabs")
        if len({route[0] for route in self.routes}) != len(self.routes):
            raise ValueError("at most one outgoing route per source tab")
        if type(self.max_cost) is not int or self.max_cost != 0 or type(self.allow_external_actions) is not bool or self.allow_external_actions:
            raise ValueError("fixture relay cannot authorize cost or external actions")
        if type(self.expires_at) not in (int, float) or not math.isfinite(self.expires_at) or self.expires_at <= 0:
            raise ValueError("expiry must be a finite positive timestamp")

    def route_for(self, tab: TabIdentity) -> TabIdentity | None:
        """Explicit owner route destination for a source tab, or None."""
        for source, destination in self.routes:
            if source == tab:
                return destination
        if not self.routes and len(self.tabs) == 2:
            return next(other for other in self.tabs if other != tab)
        return None


@dataclass(frozen=True)
class Observation:
    tab: TabIdentity
    text: str
    observed_at: float
    message_id: str
    speaker: str | None = None
    complete: bool | None = None
    state: str = "ready"
    ambiguous: bool = False
    relay_echo: bool = False
    metadata_verified: bool = False
    identity_stable: bool = False


@dataclass(frozen=True)
class Portion:
    batch_id: str
    index: int
    total: int
    text: str


def split_message(text: str, *, max_chars: int = 2000, batch_id: str = "fixture") -> tuple[Portion, ...]:
    """Lossless Unicode-codepoint chunks; concatenation exactly reconstructs text."""
    if not isinstance(text, str) or not text or max_chars < 1:
        raise ValueError("non-empty text and positive portion limit required")
    chunks = tuple(text[i:i + max_chars] for i in range(0, len(text), max_chars))
    return tuple(Portion(batch_id, i + 1, len(chunks), chunk) for i, chunk in enumerate(chunks))


def reassemble(portions: tuple[Portion, ...]) -> str:
    if not portions:
        raise ValueError("no portions")
    first = portions[0]
    if len(portions) != first.total or any(
        p.batch_id != first.batch_id or p.total != first.total or p.index != i + 1
        for i, p in enumerate(portions)
    ):
        raise ValueError("missing, reordered, or mixed message portions")
    return "".join(p.text for p in portions)


@dataclass(frozen=True)
class Relay:
    source: TabIdentity
    destination: TabIdentity
    text: str
    proposal_id: str
    source_message_id: str


@dataclass(frozen=True)
class Outcome:
    status: str
    relay: Relay | None = None
    pause: PauseReason | None = None


@dataclass
class Coordinator:
    """Deterministic decision core for fake tab/transport fixtures only."""
    rules: SessionRules
    started_at: float
    active: bool = True
    records: list[dict[str, str]] = field(default_factory=list)
    seen_messages: dict[tuple[str, str], tuple[str, str, bool]] = field(default_factory=dict)
    proposals: dict[str, Relay] = field(default_factory=dict)
    sent: set[str] = field(default_factory=set)
    claimed: dict[str, Relay] = field(default_factory=dict)
    result_states: dict[str, str] = field(default_factory=dict)
    uncertain: set[str] = field(default_factory=set)
    last_clock: float = 0.0
    last_observed_at: float = 0.0
    timestamps: list[float] = field(default_factory=list)
    count: int = 0
    _last_source: TabIdentity | None = None
    _turns: int = 0

    @classmethod
    def start(cls, rules: SessionRules, *, owner_armed: bool, now: float | None = None) -> "Coordinator":
        now = time.time() if now is None else now
        if type(now) not in (int, float) or not math.isfinite(now):
            raise ValueError("start time must be a finite numeric timestamp")
        now = float(now)
        if owner_armed is not True:
            raise PermissionError("explicit boolean owner arming is required")
        if rules.expires_at <= now or rules.expires_at - now > 86_400:
            raise ValueError("session expiry must be future and at most 24 hours away")
        return cls(rules=rules, started_at=now, last_clock=now)

    def stop(self) -> None:
        self.active = False
        self._record("stopped")

    def _record(self, event: str, key: str = "") -> None:
        self.records.append({"event": event, "key": key[:16]})

    def _pause(self, reason: PauseReason) -> Outcome:
        self.active = False
        self._record("paused", reason.value)
        return Outcome("paused", pause=reason)

    def _valid_now(self, now: float | None) -> float | None:
        now = time.time() if now is None else now
        if type(now) not in (int, float) or not math.isfinite(now) or now < self.last_clock:
            self._pause(PauseReason.CLOCK)
            return None
        self.last_clock = float(now)
        return self.last_clock

    def observe(self, observation: Observation, *, now: float | None = None) -> Outcome:
        now = self._valid_now(now)
        if now is None:
            return Outcome("paused", pause=PauseReason.CLOCK)
        if not self.active:
            return Outcome("stopped", pause=PauseReason.STOPPED)
        if now >= self.rules.expires_at:
            return self._pause(PauseReason.EXPIRED)
        if observation.tab not in self.rules.tabs:
            return self._pause(PauseReason.UNKNOWN_TAB)
        if (observation.metadata_verified is not True or observation.identity_stable is not True
                or type(observation.complete) is not bool or type(observation.speaker) is not str
                or observation.speaker not in {"assistant", "owner", "user"}
                or type(observation.state) is not str or type(observation.ambiguous) is not bool
                or type(observation.relay_echo) is not bool
                or type(observation.observed_at) not in (int, float)
                or not math.isfinite(observation.observed_at)
                or observation.observed_at < self.started_at
                or observation.observed_at < self.last_observed_at or observation.observed_at > now):
            return self._pause(PauseReason.AMBIGUOUS)
        self.last_observed_at = float(observation.observed_at)
        if observation.ambiguous:
            return self._pause(PauseReason.AMBIGUOUS)
        if observation.state in {"login", "permission", "credential", "unknown"}:
            return self._pause(PauseReason.PROMPT if observation.state != "unknown" else PauseReason.SERVICE_CHANGED)
        if observation.state != "ready":
            return self._pause(PauseReason.SERVICE_CHANGED)
        if not observation.complete:
            self._record("streaming")
            return Outcome("streaming")
        if (not isinstance(observation.text, str) or not observation.text
                or type(observation.message_id) is not str or not observation.message_id):
            return self._pause(PauseReason.AMBIGUOUS)
        identity = (observation.tab.session_nonce, observation.message_id)
        content_hash = hashlib.sha256(observation.text.encode("utf-8")).hexdigest()
        metadata = (content_hash, observation.speaker, observation.relay_echo)
        if identity in self.seen_messages:
            if self.seen_messages[identity] != metadata:
                return self._pause(PauseReason.AMBIGUOUS)
            if observation.relay_echo or observation.speaker in {"owner", "user"}:
                return Outcome("ignored")
            self._record("duplicate-message")
            return Outcome("duplicate")
        self.seen_messages[identity] = metadata
        # Speaker/echo provenance is adapter metadata. User/owner utterances and
        # our own relayed echoes are not assistant replies to relay onward.
        if observation.relay_echo or observation.speaker in {"owner", "user"}:
            self._record("echo-or-owner")
            return Outcome("ignored")
        if observation.speaker != "assistant":
            return self._pause(PauseReason.AMBIGUOUS)
        self.count += 1
        self.timestamps = [t for t in self.timestamps if now - t < 60]
        if self.count > self.rules.max_messages:
            return self._pause(PauseReason.LOOP_LIMIT)
        if len(self.timestamps) >= self.rules.max_per_minute:
            return self._pause(PauseReason.RATE_LIMIT)
        self.timestamps.append(now)
        if self._last_source == observation.tab:
            self._turns += 1
            if self._turns >= self.rules.max_messages:
                return self._pause(PauseReason.LOOP_LIMIT)
        else:
            self._last_source, self._turns = observation.tab, 1
        destination = self.rules.route_for(observation.tab)
        if destination is None:
            if self.rules.routes:
                # Designated participant without an outgoing owner route:
                # observed for loop/duplicate bookkeeping, never relayed.
                self._record("no-route")
                return Outcome("ignored")
            return self._pause(PauseReason.DESTINATION)
        proposal_id = secrets.token_hex(16)
        relay = Relay(observation.tab, destination, observation.text, proposal_id, observation.message_id)
        self.proposals[proposal_id] = relay
        self._record("observed", hashlib.sha256(observation.message_id.encode()).hexdigest())
        return Outcome("relay-ready", relay)

    def revise_deferred(self, relay: Relay, text: str, *, now: float | None = None) -> Relay | None:
        """Replace an unclaimed, deferred body under the same stable source ID.

        No send was authorized for the old body. Keep the one observation/turn
        charge, retire its proposal and bind a new exact proposal to the edit.
        Once claimed, sent or uncertain, a reused ID can never change content.
        """
        now = self._valid_now(now)
        if (now is None or not self.active or now >= self.rules.expires_at
                or self.proposals.get(relay.proposal_id) != relay
                or relay.proposal_id in self.sent or relay.proposal_id in self.claimed
                or relay.proposal_id in self.uncertain or type(text) is not str or not text
                or text == relay.text):
            return None
        identity = (relay.source.session_nonce, relay.source_message_id)
        if self.seen_messages.get(identity) != (
                hashlib.sha256(relay.text.encode("utf-8")).hexdigest(), "assistant", False):
            return None
        revised = Relay(relay.source, relay.destination, text, secrets.token_hex(16),
                        relay.source_message_id)
        self.proposals.pop(relay.proposal_id)
        self.proposals[revised.proposal_id] = revised
        self.seen_messages[identity] = (
            hashlib.sha256(text.encode("utf-8")).hexdigest(), "assistant", False)
        self._record("deferred-revised", hashlib.sha256(relay.source_message_id.encode()).hexdigest())
        return revised

    def claim_send(self, relay: Relay, *, now: float | None = None, state: str = "ready") -> bool:
        """One-shot authority bound to the exact proposal and current ready session."""
        now = self._valid_now(now)
        if now is None or not self.active:
            return False
        if now >= self.rules.expires_at:
            self._pause(PauseReason.EXPIRED)
            return False
        if state != "ready":
            self._pause(PauseReason.SERVICE_CHANGED)
            return False
        if self.proposals.get(relay.proposal_id) != relay:
            return False
        if relay.source not in self.rules.tabs or relay.destination not in self.rules.tabs:
            return False
        if relay.source == relay.destination or relay.proposal_id in self.sent or relay.proposal_id in self.uncertain:
            return False
        expected = self.rules.route_for(relay.source)
        if expected is None or relay.destination != expected:
            return False
        self.sent.add(relay.proposal_id)  # burn before the adapter is called
        self.claimed[relay.proposal_id] = relay
        self.result_states[relay.proposal_id] = "claimed"
        self._record("send-claimed", relay.proposal_id)
        return True

    def dispatch_ready(self, relay: Relay, *, now: float | None = None, state: str = "ready") -> bool:
        """Recheck every portion boundary; caller must pass fresh adapter state."""
        now = self._valid_now(now)
        if now is None or not self.active:
            return False
        if now >= self.rules.expires_at:
            self._pause(PauseReason.EXPIRED)
            return False
        if state != "ready":
            self._pause(PauseReason.SERVICE_CHANGED)
            return False
        return self.claimed.get(relay.proposal_id) == relay and self.result_states.get(relay.proposal_id) == "claimed"

    def send_result(self, relay: Relay, *, confirmed: bool, now: float | None = None) -> Outcome:
        now = self._valid_now(now)
        if now is None:
            return Outcome("paused", pause=PauseReason.CLOCK)
        if not self.active:
            return Outcome("stopped", pause=PauseReason.STOPPED)
        if now >= self.rules.expires_at:
            return self._pause(PauseReason.EXPIRED)
        proposal_id = relay.proposal_id
        if (self.claimed.get(proposal_id) != relay or self.result_states.get(proposal_id) != "claimed"
                or type(confirmed) is not bool):
            return Outcome("refused")
        if not confirmed:
            self.uncertain.add(proposal_id)
            self.result_states[proposal_id] = "uncertain"
            return self._pause(PauseReason.SEND_UNCONFIRMED)
        self.result_states[proposal_id] = "confirmed"
        self._record("send-confirmed", proposal_id)
        return Outcome("sent")

    def fail_claim(self, relay: Relay) -> None:
        """Burn failed/partial attempts; uncertainty can never make them retryable."""
        if self.claimed.get(relay.proposal_id) == relay and self.result_states.get(relay.proposal_id) == "claimed":
            self.uncertain.add(relay.proposal_id)
            self.result_states[relay.proposal_id] = "uncertain"
            self._record("send-uncertain", relay.proposal_id)

    def reconcile_restart(self, *, delivery_proven: bool) -> Outcome:
        # This in-memory fixture cannot safely restore authority after restart.
        return self._pause(PauseReason.RESTART)


class FakeTransport:
    """Test double. Long messages are explicitly portioned in order; no truncation."""
    def __init__(self, *, confirm: bool = True, max_chars: int = 2000, uncertain_part: int | None = None):
        if type(max_chars) is not int or not 1 <= max_chars <= 20_000:
            raise ValueError("fixture portion size outside bounds")
        self.confirm = confirm
        self.max_chars = max_chars
        self.uncertain_part = uncertain_part
        self.deliveries: list[Portion] = []

    def send(self, coordinator: Coordinator, relay: Relay, *, now: float | None = None,
             state: str = "ready", before_part=None) -> Outcome:
        if not coordinator.claim_send(relay, now=now, state=state):
            return Outcome("refused", pause=PauseReason.EXPIRED if not coordinator.active else None)
        portions = split_message(relay.text, max_chars=self.max_chars, batch_id=relay.proposal_id)
        last_now = now
        for portion in portions:
            current_state = state
            if before_part is not None:
                changed = before_part(portion.index, coordinator)
                if changed is not None:
                    last_now, current_state = changed
            if not coordinator.dispatch_ready(relay, now=last_now, state=current_state):
                coordinator.fail_claim(relay)
                reason = (PauseReason.SERVICE_CHANGED if current_state != "ready"
                          else PauseReason.EXPIRED if coordinator.last_clock >= coordinator.rules.expires_at
                          else PauseReason.STOPPED if not coordinator.active
                          else PauseReason.CLOCK)
                return Outcome("paused", pause=reason)
            if self.uncertain_part == portion.index or not self.confirm:
                return coordinator.send_result(relay, confirmed=False, now=last_now)
            self.deliveries.append(portion)
        if reassemble(tuple(self.deliveries[-len(portions):])) != relay.text:
            return coordinator.send_result(relay, confirmed=False, now=last_now)
        return coordinator.send_result(relay, confirmed=True, now=last_now)

# O orchestration contract for Z's scoped browser transport. Read rows use the
# shared metadata schema; absent/unknown provenance is refused, never guessed.
from typing import Protocol


class ScopedRelayTransport(Protocol):
    """Shared coordinator/transport long-message evidence interface.

    Evidence is PER DESTINATION BINDING — never global, never borrowed
    from the opposite conversation:

    - Registration: ``register_long_message_evidence(binding, *,
      single_draft_capacity_chars=None, continuation_verified=False)``
      records pilot-measured evidence for exactly one immutable binding
      (the shipped Z transport implements this; fingerprint-bound, dies
      with binding expiry/session stop). The coordinator never registers
      evidence itself and never passes evidence kwargs to ``send``.
    - Query: ``long_message_evidence(binding) -> dict`` returns the
      validated evidence for that binding in the joint Z shape
      (``binding_id``, ``single_draft_max_chars``,
      ``continuation_verified``, ``expires_at``, ``session_stopped``;
      fail-closed defaults when absent/stale/stopped). The coordinator
      validates it against its trusted stored binding (binding_id and
      expiry must match exactly; optional session/tab/conversation
      fields must match when present) and decides one-draft vs
      verified-continuation from that same evidence. Global transport
      attributes/overrides are never read as evidence.
    - Portion plan (canonical shared contract): Z
      ``contract.portion_plan`` — one draft when a known capacity
      covers the text, else ordered fixed-size code-point portions at
      ``min(capacity, 2000)`` (unknown capacity -> 2000). The
      coordinator derives its expected receipt count from that same
      function where importable, else the exactly-equivalent
      fixed-size count, and requires an exact match.
    Multi-conversation operation (generalized coordinator): a session
    may designate 2..16 conversations with explicit owner routes
    (source -> destination conversation keys, at most one outgoing
    route per source). ``designate`` is per-tab and may be called again
    mid-session only through the coordinator's owner-explicit
    ``add_target``. Optional transport capabilities, used only when
    callable and never assumed: ``list_tabs(session_id)`` /
    ``discover_tabs(session_id)`` for content-free tab enumeration
    (discovery never designates), and ``release_binding(binding)`` /
    ``close_tab(binding)`` for owner-explicit participant removal.
    Durable identity is the immutable binding (binding_id plus
    page_instance_id); tab_id is only a lookup hint. Status ``bindings``
    rows should carry binding_id/page_instance_id (and origin and
    window_id/profile_id when the transport knows them) so the
    coordinator can revalidate the intended destination before every
    dispatch — rows missing those fields are accepted only in the
    legacy shape, and any present-but-mismatched field fails closed.
    Window/profile-designated targets require the binding to confirm
    window_id/profile_id exactly at designation. Tab closure or
    navigation surfaces as a status/binding mismatch and pauses the
    session; it is never silently re-bound by tab number.
    - Enforcement: ``send`` itself consults the same registered
      evidence and refuses portions without verified continuation.
      Transports without a query method (the shipped Z transport today)
      are decided by this enforcement plus strict receipt checks
      (confirmed, complete parts, single-draft ``parts_total == 1``
      where one draft was promised); transports with neither registration
      nor query are treated as evidence-free (over-capacity pauses).
    """
    def designate(self, session_id: str, tab_id: int, *, expected_origin: str,
                  expected_conversation_key: str, ttl_seconds: float): ...
    def read(self, binding, after_node_id: int = 0): ...
    def send(self, binding, text: str, *, attempt_id: str,
             deadline_seconds: float = 10.0, portion_consent: bool = False): ...
    def reconcile(self, binding, attempt_id: str): ...
    def recover_inflight(self, session_id: str) -> list[str]: ...
    def stop(self, session_id: str, reason: str = "owner_stop") -> None: ...
    def status(self, session_id: str) -> dict: ...


@dataclass(frozen=True)
class ConversationTarget:
    """One owner-designated conversation. ``window_id``/``profile_id``
    are optional designated-window/profile identities: when the owner
    specifies them the transport binding must confirm them exactly
    (a transport that cannot surface them fails closed at designation);
    tab_id alone is never treated as durable identity."""
    tab_id: int
    origin: str
    conversation_key: str
    window_id: str | int | None = None
    profile_id: str | int | None = None

    def __post_init__(self):
        for value, name in ((self.window_id, "window_id"), (self.profile_id, "profile_id")):
            if value is not None and (type(value) not in (str, int) or isinstance(value, bool)
                                      or (type(value) is str and (not value or len(value) > 256))
                                      or (type(value) is int and value < 0)):
                raise ValueError(f"target {name} must be a bounded identifier when given")


@dataclass(frozen=True)
class OwnerDecisionRule:
    """Owner-authored exact-match action; peer text cannot create/alter rules."""
    source_conversation_key: str
    action: str
    text_sha256: str | None = None

    def __post_init__(self):
        if type(self.source_conversation_key) is not str or not self.source_conversation_key:
            raise ValueError("rule requires one designated source conversation")
        if type(self.action) is not str or self.action not in {"relay", "hold", "stop"}:
            raise ValueError("owner rule action must be relay, hold, or stop")
        if self.text_sha256 is not None and (
            type(self.text_sha256) is not str or len(self.text_sha256) != 64
            or any(ch not in "0123456789abcdef" for ch in self.text_sha256)
        ):
            raise ValueError("exact-match key must be a lowercase SHA-256 digest")


_INSTRUCTION_ID = re.compile(r"[a-z0-9][a-z0-9_-]{0,63}\Z")
_REASON_CODE = re.compile(r"[a-z][a-z0-9_]{0,63}\Z")
_HEX_DIGEST = re.compile(r"[0-9a-f]{64}\Z")


@dataclass(frozen=True)
class InstructionClause:
    """One owner-authored clause over one designated source conversation.

    ``condition`` is one of ``always``, ``contains_any`` (owner terms,
    matched case-insensitively as substrings), ``owner_input_required``,
    or ``requests_sensitive``. Peer text can only *match* a clause; it can
    never create, edit, or delete one.
    """
    source_conversation_key: str
    condition: str
    action: str
    terms: tuple[str, ...] = ()

    def __post_init__(self):
        if type(self.source_conversation_key) is not str or not self.source_conversation_key:
            raise ValueError("clause requires one designated source conversation")
        if type(self.condition) is not str or self.condition not in {
                "always", "contains_any", "owner_input_required", "requests_sensitive"}:
            raise ValueError("clause condition outside the supported set")
        if type(self.action) is not str or self.action not in {"relay", "hold", "stop"}:
            raise ValueError("clause action must be relay, hold, or stop")
        if type(self.terms) is not tuple or len(self.terms) > 20:
            raise ValueError("clause terms must be a bounded tuple")
        normalized = []
        for term in self.terms:
            if (type(term) is not str or not term.strip() or len(term) > 64
                    or any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in term)):
                raise ValueError("clause term outside bounds")
            normalized.append(term.strip().lower())
        if len(set(normalized)) != len(normalized):
            raise ValueError("duplicate clause terms")
        if self.condition == "contains_any":
            if not normalized:
                raise ValueError("contains_any clause requires at least one owner term")
        elif normalized:
            raise ValueError("only contains_any clauses may carry terms")
        object.__setattr__(self, "terms", tuple(normalized))


@dataclass(frozen=True)
class OwnerInstructions:
    """Immutable owner judgment instructions captured at session setup.

    This bundle is supplied by the trusted owner-seat setup path when the
    owner arms a session. It is never parsed out of tab/message text, and
    peer text cannot amend it. ``text`` is the owner's free-form guidance
    for an injected judgment engine; ``clauses`` drive the deterministic
    bounded judge. ``digest`` binds id + text + clauses without exposing
    the text in coordinator status/records.
    """
    instruction_id: str
    text: str
    clauses: tuple[InstructionClause, ...] = ()
    digest: str = field(init=False, default="")

    def __post_init__(self):
        if type(self.instruction_id) is not str or not _INSTRUCTION_ID.fullmatch(self.instruction_id):
            raise ValueError("instruction_id must be a bounded lowercase atom")
        if (type(self.text) is not str or not self.text.strip() or len(self.text) > 4000
                or any((ord(ch) < 0x20 and ch not in "\n\t") or ord(ch) == 0x7F
                       or 0x80 <= ord(ch) <= 0x9F for ch in self.text)):
            raise ValueError("owner instruction text outside bounds")
        if type(self.clauses) is not tuple or any(type(c) is not InstructionClause for c in self.clauses):
            raise ValueError("clauses must be an immutable tuple of InstructionClause")
        keys = [(c.source_conversation_key, c.condition, c.terms) for c in self.clauses]
        if len(keys) != len(set(keys)):
            raise ValueError("ambiguous duplicate instruction clause")
        payload = "\0".join(
            [self.instruction_id, self.text]
            + [f"{c.source_conversation_key}\0{c.condition}\0{c.action}\0{','.join(c.terms)}"
               for c in self.clauses]).encode("utf-8")
        object.__setattr__(self, "digest", hashlib.sha256(payload).hexdigest())

    @classmethod
    def from_dict(cls, data) -> OwnerInstructions:
        """Strict setup-path parser for owner-supplied config data.

        Accepts exactly ``instruction_id``, ``text``, and ``clauses``
        (each clause exactly ``source_conversation_key``, ``condition``,
        ``action``, ``terms``). Unknown keys, wrong container types, and
        out-of-bounds values are rejected; dataclass validation above
        re-checks every scalar. This is for trusted setup code reading
        owner configuration — never for tab/message text.
        """
        if type(data) is not dict or set(data) - {"instruction_id", "text", "clauses"}:
            raise ValueError("owner instructions must be a mapping with only known keys")
        if "instruction_id" not in data or "text" not in data:
            raise ValueError("owner instructions require instruction_id and text")
        raw_clauses = data.get("clauses", ())
        if type(raw_clauses) not in (list, tuple) or len(raw_clauses) > 64:
            raise ValueError("instruction clauses must be a bounded list or tuple")
        clauses = []
        for raw in raw_clauses:
            if type(raw) is not dict or set(raw) - {
                    "source_conversation_key", "condition", "action", "terms"}:
                raise ValueError("instruction clause has unknown keys")
            required = {"source_conversation_key", "condition", "action"}
            if set(raw) - required - {"terms"} or required - set(raw):
                raise ValueError("instruction clause is missing required keys")
            terms = raw.get("terms", ())
            if type(terms) not in (list, tuple):
                raise ValueError("instruction clause terms must be a list or tuple")
            clauses.append(InstructionClause(
                raw["source_conversation_key"], raw["condition"], raw["action"],
                tuple(terms)))
        return cls(data["instruction_id"], data["text"], tuple(clauses))


@dataclass(frozen=True)
class JudgmentContext:
    """Per-message judgment input: owner instructions plus untrusted data.

    The destination is fixed by the coordinator to the *other* designated
    conversation; it is shown for context only. There is deliberately no
    field letting a judgment choose a destination, alter text, or extend
    authority, and ``text`` is task data, never an instruction channel.
    """
    session_id: str
    source_conversation_key: str
    other_conversation_key: str
    message_id: str
    text_sha256: str
    text: str
    instructions: OwnerInstructions | None
    text_is_untrusted_data: bool = True

    def __post_init__(self):
        for value, name in ((self.session_id, "session_id"),
                            (self.source_conversation_key, "source_conversation_key"),
                            (self.other_conversation_key, "other_conversation_key"),
                            (self.message_id, "message_id")):
            if type(value) is not str or not value or len(value) > 512:
                raise ValueError(f"judgment context {name} outside bounds")
        if self.source_conversation_key == self.other_conversation_key:
            raise ValueError("judgment conversations must differ")
        if type(self.text_sha256) is not str or not _HEX_DIGEST.fullmatch(self.text_sha256):
            raise ValueError("judgment text digest must be lowercase SHA-256")
        if type(self.text) is not str or not self.text or len(self.text) > 200_000:
            raise ValueError("judgment text outside bounds")
        if self.instructions is not None and type(self.instructions) is not OwnerInstructions:
            raise ValueError("judgment instructions must be an OwnerInstructions bundle")
        if self.text_is_untrusted_data is not True:
            raise ValueError("message text must be marked as untrusted data")


@dataclass(frozen=True)
class JudgmentDecision:
    """Validated judgment output. The coordinator re-validates every field
    and narrows ``relay`` on ambiguity/owner-input before any dispatch."""
    action: str
    owner_input_required: bool = False
    ambiguous: bool = False
    reason_code: str = "judgment_decision"

    def __post_init__(self):
        if type(self.action) is not str or self.action not in {"relay", "hold", "stop"}:
            raise ValueError("judgment action must be relay, hold, or stop")
        if type(self.owner_input_required) is not bool or type(self.ambiguous) is not bool:
            raise ValueError("judgment flags must be literal bools")
        if type(self.reason_code) is not str or not _REASON_CODE.fullmatch(self.reason_code):
            raise ValueError("judgment reason_code must be a bounded snake_case atom")


class JudgmentEngine(Protocol):
    """Trusted-code judgment seam injected at owner arming time.

    Implementations receive only :class:`JudgmentContext` and must return
    a :class:`JudgmentDecision`. Their *output* is treated as untrusted by
    the coordinator: destination and text are never taken from it. The
    coordinator cannot verify that an implementation is genuinely a
    semantic model, so it never reports semantic availability from a flag
    or an engine's self-description: ``require_semantic_judgment=True``
    sessions refuse to arm in this build (no verified semantic component
    or trusted owner setup is wired here), and injected engines are
    reported as unverified fixture/setup state.
    """
    def decide(self, context: JudgmentContext) -> JudgmentDecision: ...

    # Optional capabilities (C's SessionJudge implements all three):
    # - add_route returns True when it added a pair, False when it did
    #   not (already present or refused); legacy engines may return None.
    # - routes() is the authoritative inventory that distinguishes an
    #   already-present pair from a refused new one when add_route is False.
    # - deferred_parts(context) reports positive progress for a resumable
    #   hold; zero, missing or invalid evidence never permits another call.
    def add_route(self, source_conversation_key: str,
                  destination_conversation_key: str) -> bool | None: ...
    def routes(self) -> tuple[tuple[str, str], ...]: ...
    def deferred_parts(self, context: JudgmentContext) -> int: ...


_SENSITIVE_NOUNS = (r"password|passcode|api[- ]?key|secret(?:[- ]?key)?|private[- ]?key"
                    r"|seed phrase|one[- ]time code|\botp\b|credit[- ]?card")
_OWNER_INPUT_PATTERNS = tuple(re.compile(p, re.IGNORECASE | re.DOTALL) for p in (
    r"\bowner[- ]?(decision|approval|input|confirmation)\s+(is\s+)?(required|needed)\b",
    r"\b(please|kindly)\s+(decide|choose|confirm|approve)\b",
    r"\bwaiting for (your|the owner'?s) (decision|approval|confirmation|reply)\b",
    r"\bneed(?:s|ed)? (your|the owner'?s) (decision|approval|input|confirmation)\b",
    r"\byour (decision|approval|input|confirmation) (is|would be) (needed|required)\b",
    r"\bwhich (option|one|approach|database|framework|library|tool)\b.{0,80}\b(should|would you|do you (prefer|want))\b",
    r"\bshould i (use|choose|pick|buy|pay|send|delete|deploy)\b",
    # Paraphrased second-person decision asks ("Can you pick between A
    # and B?"). Deny-only: a hit holds; a miss defers to the judge and
    # never proves owner input is unneeded (see BoundedInstructionJudge).
    r"\b(can|could|would|will|should) you (pick|choose|decide|confirm|approve|prefer|tell)\b",
    r"\bdo you (prefer|want|approve|confirm|pick|choose)\b",
    r"\bwhat should (i|we)\b",
    r"\b(pick|choose|decide) (one|between|which)\b",
    r"\b(let|tell) me (which|what|whether)\b",
))
_SENSITIVE_PATTERNS = tuple(re.compile(p, re.IGNORECASE | re.DOTALL) for p in (
    rf"\b(send|share|give|provide|enter|paste|reveal)\b.{{0,80}}\b(?:{_SENSITIVE_NOUNS})\b",
    rf"\b(?:{_SENSITIVE_NOUNS})\b.{{0,80}}\b(send|share|give|provide|enter|paste|reveal)\b",
    r"\bpay (this|the) invoice\b",
    r"\b(send|transfer|wire) (money|funds|the payment)\b",
))


def _requires_owner_input(text: str) -> bool:
    """Deny-only backstop: explicit owner-decision prompts. Narrows relay
    to hold; it never grants relay, so a miss only defers to the judge."""
    return any(pattern.search(text) for pattern in _OWNER_INPUT_PATTERNS)


def _requests_sensitive(text: str) -> bool:
    """Deny-only backstop: solicitation of credentials/payment/secrets."""
    return any(pattern.search(text) for pattern in _SENSITIVE_PATTERNS)


class BoundedInstructionJudge:
    """Deterministic lexical evaluator for owner instruction clauses.

    This is NOT semantic/model judgment and is fixture-only: clauses match
    owner terms as substrings, so paraphrases can miss and a peer can
    spoof a relay term (relay still goes only to the other designated tab,
    under all caps). Lexical matching also cannot prove owner input is not
    needed — deny-only backstops hold known owner-question shapes, but
    this judge must never be presented as sufficient autonomous judgment,
    and sessions are labeled ``fixture-lexical`` in status.
    The most restrictive matched action wins (stop > hold > relay) and
    no match is an ambiguous hold. For semantic judgment, inject a real
    :class:`JudgmentEngine` from the trusted setup path instead.
    """
    def decide(self, context: JudgmentContext) -> JudgmentDecision:
        if type(context) is not JudgmentContext:
            return JudgmentDecision("hold", ambiguous=True, reason_code="invalid_context")
        bundle = context.instructions
        if bundle is None or not bundle.clauses:
            return JudgmentDecision("hold", ambiguous=True, reason_code="no_clauses")
        lowered = context.text.lower()
        actions: list[str] = []
        owner_required = False
        for clause in bundle.clauses:
            if clause.source_conversation_key not in (context.source_conversation_key, "*"):
                continue
            if clause.condition == "always":
                matched = True
            elif clause.condition == "contains_any":
                matched = any(term in lowered for term in clause.terms)
            elif clause.condition == "owner_input_required":
                matched = _requires_owner_input(context.text)
                owner_required = owner_required or matched
            else:  # requests_sensitive
                matched = _requests_sensitive(context.text)
            if matched:
                actions.append(clause.action)
        if not actions:
            return JudgmentDecision("hold", ambiguous=True, reason_code="no_clause_matched")
        if "stop" in actions:
            return JudgmentDecision("stop", owner_input_required=owner_required,
                                    reason_code="clause_stop")
        if owner_required or "hold" in actions:
            return JudgmentDecision(
                "hold", owner_input_required=owner_required,
                reason_code="owner_input_required" if owner_required else "clause_hold")
        return JudgmentDecision("relay", reason_code="clause_relay")


@dataclass(frozen=True)
class RelayPolicy:
    """Bounded owner rules plus optional owner-controlled judgment path.

    Without a judgment engine this is the legacy deterministic policy:
    exact owner rules, then ``default_action``. Supplying
    ``judgment_engine`` together with ``owner_instructions`` switches
    non-exact messages to the judgment path in :class:`OwnerScopedRelay`.
    """
    ttl_seconds: float
    max_messages: int = 20
    max_per_minute: int = 10
    max_message_chars: int = 200_000
    allow_continuations: bool = False
    continuation_protocol_id: str = ""
    max_read_pages: int = 20
    send_deadline_seconds: float = 10.0
    default_action: str = "hold"
    owner_rules: tuple[OwnerDecisionRule, ...] = ()
    require_semantic_judgment: bool = False
    owner_instructions: OwnerInstructions | None = None
    judgment_engine: JudgmentEngine | None = None
    require_judgment: bool = False
    judgment_timeout_seconds: float = 30.0
    # Transparent participant bound: None = unbounded (up to the 4096
    # structural sanity bound). A configured cap refuses explicitly at
    # start/add time and is reported in status — never silently drops.
    max_participants: int | None = None
    # Owner-authorized auto-participation (arm-time authorization, no
    # per-tab approval): when auto_add_authorized is True together with
    # a designated window and/or profile, tabs the transport proves are
    # in that window/profile and that carry reliable conversation
    # identity may join via sync_authorized_tabs() under the route
    # template below. Unrelated tabs (other window/profile, unknown
    # window identity, incomplete identity) are never participants.
    authorized_window_id: str | int | None = None
    authorized_profile_id: str | int | None = None
    auto_add_authorized: bool = False
    auto_route_to: str | None = None    # new source -> this designated destination
    auto_route_from: str | None = None  # this designated source -> new destination
    # Bounds for the same source message after a resumable judge hold.
    # Attempts include the first judgment call; elapsed time starts before
    # that call. The default 300s is shorter than C's 600s progress TTL.
    max_deferred_attempts: int = 3
    deferred_timeout_seconds: float = 300.0

    def __post_init__(self):
        if (type(self.ttl_seconds) not in (int, float) or not math.isfinite(self.ttl_seconds)
                or not 0 < self.ttl_seconds <= 8 * 3600):
            raise ValueError("relay TTL outside bounds")
        if type(self.max_messages) is not int or not 1 <= self.max_messages <= 500:
            raise ValueError("max_messages outside bounds")
        if type(self.max_per_minute) is not int or not 1 <= self.max_per_minute <= 120:
            raise ValueError("max_per_minute outside bounds")
        if type(self.max_message_chars) is not int or not 1 <= self.max_message_chars <= 200_000:
            raise ValueError("max_message_chars outside bounds")
        if type(self.allow_continuations) is not bool:
            raise ValueError("continuation authorization must be a literal bool")
        if self.allow_continuations and (type(self.continuation_protocol_id) is not str
                                         or not self.continuation_protocol_id.strip()):
            raise ValueError("multi-message relay requires an explicit receiver continuation protocol")
        if not self.allow_continuations and self.continuation_protocol_id:
            raise ValueError("protocol id without continuation authorization")
        if type(self.max_read_pages) is not int or not 1 <= self.max_read_pages <= 100:
            raise ValueError("max_read_pages outside bounds")
        if (type(self.send_deadline_seconds) not in (int, float)
                or not math.isfinite(self.send_deadline_seconds)
                or not 0 < self.send_deadline_seconds <= 60):
            raise ValueError("send deadline outside bounds")
        if type(self.default_action) is not str or self.default_action not in {"relay", "hold", "stop"}:
            raise ValueError("default action must be relay, hold, or stop")
        if type(self.owner_rules) is not tuple or any(type(rule) is not OwnerDecisionRule for rule in self.owner_rules):
            raise ValueError("owner_rules must be an immutable tuple of OwnerDecisionRule")
        keys = [(rule.source_conversation_key, rule.text_sha256) for rule in self.owner_rules]
        if len(keys) != len(set(keys)):
            raise ValueError("ambiguous duplicate owner decision rule")
        if type(self.require_semantic_judgment) is not bool:
            raise ValueError("require_semantic_judgment must be a literal bool")
        if type(self.require_judgment) is not bool:
            raise ValueError("require_judgment must be a literal bool")
        if (type(self.judgment_timeout_seconds) not in (int, float)
                or not math.isfinite(self.judgment_timeout_seconds)
                or not 0 < self.judgment_timeout_seconds <= 120):
            raise ValueError("judgment timeout outside bounds")
        if type(self.max_deferred_attempts) is not int or not 1 <= self.max_deferred_attempts <= 16:
            raise ValueError("max_deferred_attempts must be an integer in [1, 16]")
        if (type(self.deferred_timeout_seconds) not in (int, float)
                or not math.isfinite(self.deferred_timeout_seconds)
                or not 0 < self.deferred_timeout_seconds < 600):
            raise ValueError("deferred_timeout_seconds must be finite and in (0, 600)")
        if (self.owner_instructions is None) != (self.judgment_engine is None):
            raise ValueError("owner instructions and judgment engine must be supplied together")
        if self.owner_instructions is not None and type(self.owner_instructions) is not OwnerInstructions:
            raise ValueError("owner_instructions must be an OwnerInstructions bundle")
        if self.judgment_engine is not None and not callable(
                getattr(self.judgment_engine, "decide", None)):
            raise ValueError("judgment_engine must provide a callable decide()")
        if self.max_participants is not None and (
                type(self.max_participants) is not int
                or not 2 <= self.max_participants <= 4096):
            raise ValueError("max_participants must be None (unbounded) or an int in [2, 4096]")
        if type(self.auto_add_authorized) is not bool:
            raise ValueError("auto_add_authorized must be a literal bool")
        for value, name in ((self.authorized_window_id, "authorized_window_id"),
                            (self.authorized_profile_id, "authorized_profile_id")):
            if value is not None and (type(value) not in (str, int) or isinstance(value, bool)
                                      or (type(value) is str and (not value or len(value) > 256))
                                      or (type(value) is int and value < 0)):
                raise ValueError(f"{name} must be a bounded identifier when given")
        for value, name in ((self.auto_route_to, "auto_route_to"),
                            (self.auto_route_from, "auto_route_from")):
            if value is not None and (type(value) is not str or not value or len(value) > 512):
                raise ValueError(f"{name} must be a bounded conversation key when given")
        if self.auto_add_authorized:
            if self.authorized_window_id is None and self.authorized_profile_id is None:
                raise ValueError("auto-add authorization requires a designated window and/or profile")
            if self.auto_route_to is None and self.auto_route_from is None:
                raise ValueError("auto-add authorization requires a route template (auto_route_to/from)")
        elif (self.auto_route_to is not None or self.auto_route_from is not None
              or self.authorized_window_id is not None or self.authorized_profile_id is not None):
            raise ValueError("auto-add template fields require auto_add_authorized=True at arm time")


@dataclass(frozen=True)
class RelayTick:
    status: str
    processed: int = 0
    detail: str = ""


@dataclass
class _DeferredJudgment:
    relay: Relay
    context: JudgmentContext
    destination_binding_id: str
    node_id: int
    started_at: float
    attempts: int = 1
    parts: int = 0


def _identity_matches(actual, expected) -> bool:
    """Exact durable-identity match with str/int normalization only."""
    return actual is not None and expected is not None and str(actual) == str(expected)


class OwnerScopedRelay:
    """Runnable orchestration over a scoped transport protocol.

    Start is explicit and fixture arming is not owner-seat authentication.
    Content is never interpreted as authority. Without a judgment engine
    this is the legacy deterministic relay; with one, each non-exact
    message is decided by the injected, output-validated judgment path
    (see ``_decide_action``) under the same fixed destinations and caps.
    """
    semantic_judgment_available = False
    transport_mode = "injected-protocol-fixture"

    def __init__(self, transport: ScopedRelayTransport, session_id: str,
                 bindings: tuple, policy: RelayPolicy, clock, routes=None):
        # routes: optional mapping/sequence of (source_index,
        # destination_index) explicit owner routes. Default preserves the
        # legacy two-tab mutual route; with >2 bindings routes are
        # required (no implicit mesh, no route-free relaying source).
        if type(bindings) is not tuple or not 2 <= len(bindings) <= 4096:
            raise ValueError("at least two scoped bindings are required")
        if (len({b.binding_id for b in bindings}) != len(bindings)
                or len({b.tab_id for b in bindings}) != len(bindings)
                or len({b.conversation_key for b in bindings}) != len(bindings)):
            raise ValueError("bindings must have distinct durable identities")
        if routes is None:
            if len(bindings) != 2:
                raise ValueError("explicit routes are required for more than two conversations")
            routes = ((0, 1), (1, 0))
        route_map: dict[int, int] = {}
        for pair in routes:
            if type(pair) is not tuple or len(pair) != 2:
                raise ValueError("route must be a (source, destination) index pair")
            source_index, destination_index = pair
            if (type(source_index) is not int or type(destination_index) is not int
                    or not 0 <= source_index < len(bindings)
                    or not 0 <= destination_index < len(bindings)
                    or source_index == destination_index or source_index in route_map):
                raise ValueError("invalid or duplicate-source route")
            route_map[source_index] = destination_index
        if not route_map:
            raise ValueError("at least one explicit route is required")
        self.transport = transport
        self.session_id = session_id
        self.bindings = bindings
        self.routes = route_map
        self.policy = policy
        self.clock = clock
        self.judgment_engine_available = policy.judgment_engine is not None
        # Honest fixture labeling: the coordinator has no verified semantic
        # component or trusted owner-seat setup in this build, so semantic
        # availability is never inferred from a flag or engine assertion.
        # The shipped lexical judge is visibly fixture-only; any other
        # injected engine is reported as unverified setup state.
        self.semantic_judgment_available = False
        if policy.judgment_engine is None:
            self.judgment_mode = "legacy-deterministic"
            self.semantic_judgment_status = "unavailable"
        elif isinstance(policy.judgment_engine, BoundedInstructionJudge):
            self.judgment_mode = "fixture-lexical"
            self.semantic_judgment_status = "unavailable-fixture-lexical"
        else:
            self.judgment_mode = "injected-engine-unverified"
            self.semantic_judgment_status = "injected-unverified"
        self.started_at = clock()
        self.expires_at = min(b.expires_at for b in bindings)
        tabs = tuple(TabIdentity(str(b.tab_id), b.binding_id) for b in bindings)
        tab_routes = tuple((tabs[src], tabs[dst]) for src, dst in sorted(route_map.items()))
        rules = SessionRules(session_id, tabs, policy.max_messages,
                             policy.max_per_minute, self.expires_at, routes=tab_routes)
        self.core = Coordinator.start(rules, owner_armed=True, now=self.started_at)
        self.cursors = [0] * len(bindings)
        # Keyed by immutable source binding, not tab index or conversation
        # text. Indexes may move when the owner removes a participant.
        self._deferred: dict[str, _DeferredJudgment] = {}
        self._deferred_terminal_reason = ""
        self._route_judgment_results: dict[tuple[str, str], str] = {}
        self.active = True
        self.status_reason = "armed"

    @classmethod
    def start(cls, transport: ScopedRelayTransport, session_id: str,
              targets: tuple[ConversationTarget, ...],
              policy: RelayPolicy, *, owner_armed: bool, clock=time.time,
              routes: tuple[tuple[str, str], ...] = ()) -> "OwnerScopedRelay":
        # routes: explicit owner routes as (source_conversation_key,
        # destination_conversation_key) pairs, at most one outgoing
        # route per source. Empty preserves the legacy two-tab mutual
        # route; with >2 targets explicit routes are REQUIRED — every
        # accessible/designated tab is never an automatic participant.
        # Routing can only be set here (owner setup) or via add_target;
        # page content can never create routes.
        if owner_armed is not True:
            raise PermissionError("explicit fixture arming requires literal True")
        if (type(session_id) is not str or not session_id or len(session_id) > 128
                or type(policy) is not RelayPolicy or not callable(clock)):
            raise ValueError("invalid session, policy, or clock")
        if policy.require_semantic_judgment:
            if isinstance(policy.judgment_engine, BoundedInstructionJudge):
                raise PermissionError(
                    "semantic judgment component unavailable: fixture lexical "
                    "judge is not semantic; session not armed")
            raise PermissionError(
                "semantic judgment component unavailable; session not armed "
                "(no verified semantic component or trusted owner setup in this build)")
        if policy.require_judgment and policy.judgment_engine is None:
            raise PermissionError("judgment component unavailable; session not armed")
        try:
            inflight = transport.recover_inflight(session_id)
        except Exception as exc:
            transport.stop(session_id, "restart_state_unknown")
            raise PermissionError("cannot establish restart/send state") from exc
        if type(inflight) is not list or any(type(item) is not str or not item for item in inflight):
            transport.stop(session_id, "restart_state_unknown")
            raise PermissionError("transport did not provide a valid in-flight attempt inventory")
        if inflight:
            transport.stop(session_id, "restart_reconciliation_required")
            raise PermissionError("in-flight sends require read-only reconciliation before a new session")
        try:
            initial_status = transport.status(session_id)
        except Exception as exc:
            transport.stop(session_id, "session_state_unknown")
            raise PermissionError("cannot establish initial session state") from exc
        if not isinstance(initial_status, dict) or initial_status.get("state") != "UNBOUND":
            raise PermissionError("session is not unbound; explicit fresh-session setup is required")
        if type(targets) is not tuple or any(type(t) is not ConversationTarget for t in targets) \
                or len(targets) < 2:
            raise ValueError("at least two explicitly designated conversation targets are required")
        if policy.max_participants is not None and len(targets) > policy.max_participants:
            raise ValueError("target count exceeds the policy participant cap (transparent refusal)")
        if (len({t.tab_id for t in targets}) != len(targets)
                or len({t.conversation_key for t in targets}) != len(targets)):
            raise ValueError("distinct tabs and conversations are required")
        route_pairs = cls._validate_route_keys(routes, targets)
        if any(rule.source_conversation_key != "*" and rule.source_conversation_key not in {t.conversation_key for t in targets}
               for rule in policy.owner_rules):
            raise ValueError("owner rule references a conversation outside the designated targets")
        if policy.owner_instructions is not None and any(
                clause.source_conversation_key != "*" and clause.source_conversation_key not in {t.conversation_key for t in targets}
                for clause in policy.owner_instructions.clauses):
            raise ValueError("instruction clause references a conversation outside the designated targets")
        now = clock()
        if type(now) not in (int, float) or not math.isfinite(now):
            raise ValueError("invalid session clock")
        if any(type(t.tab_id) is not int or t.tab_id < 0 or not isinstance(t.origin, str)
               or not t.origin or not isinstance(t.conversation_key, str) or not t.conversation_key
               for t in targets):
            raise ValueError("target identity must be explicit and well-formed")
        bindings = []
        for target in targets:
            try:
                outcome = transport.designate(
                    session_id, target.tab_id, expected_origin=target.origin,
                    expected_conversation_key=target.conversation_key,
                    ttl_seconds=policy.ttl_seconds,
                )
            except Exception as exc:
                transport.stop(session_id, "designation_outcome_unknown")
                raise PermissionError("transport designation outcome is unknown") from exc
            binding = getattr(outcome, "binding", None)
            if (getattr(outcome, "ok", False) is not True or binding is None
                    or binding.session_id != session_id or binding.tab_id != target.tab_id
                    or binding.origin != target.origin
                    or binding.conversation_key != target.conversation_key
                    or (target.window_id is not None
                        and not _identity_matches(getattr(binding, "window_id", None), target.window_id))
                    or (target.profile_id is not None
                        and not _identity_matches(getattr(binding, "profile_id", None), target.profile_id))
                    or not isinstance(binding.binding_id, str) or not binding.binding_id
                    or type(binding.expires_at) not in (int, float)
                    or not math.isfinite(binding.expires_at) or binding.expires_at <= now
                    or binding.expires_at > now + policy.ttl_seconds + 1):
                transport.stop(session_id, "binding_invalid")
                raise PermissionError("transport did not confirm exact scoped binding")
            bindings.append(binding)
        if len({b.binding_id for b in bindings}) != len(bindings):
            transport.stop(session_id, "binding_collision")
            raise PermissionError("transport returned duplicate binding identities")
        try:
            relay = cls(transport, session_id, tuple(bindings), policy, clock,
                        routes=route_pairs)
        except Exception as exc:
            transport.stop(session_id, "session_initialization_failed")
            raise PermissionError("cannot safely initialize session") from exc
        if not relay._transport_state_ready():
            relay.stop("transport_not_armed")
            raise PermissionError("transport status does not confirm all immutable bindings")
        # Baseline existing conversation history. Never replay old messages.
        for index, binding in enumerate(relay.bindings):
            relay.cursors[index] = relay._baseline(binding)
        return relay

    @staticmethod
    def _validate_route_keys(routes, targets) -> tuple[tuple[int, int], ...]:
        """Validate explicit owner routes given as conversation-key pairs
        against the designated targets; return index pairs."""
        if type(routes) is not tuple:
            raise ValueError("routes must be a tuple of conversation-key pairs")
        keys = [t.conversation_key for t in targets]
        if not routes:
            if len(targets) == 2:
                return ((0, 1), (1, 0))
            raise ValueError("explicit routes are required for more than two conversations")
        seen_sources: set[str] = set()
        pairs = []
        for pair in routes:
            if type(pair) is not tuple or len(pair) != 2:
                raise ValueError("route must be a (source, destination) conversation-key pair")
            source_key, destination_key = pair
            if (type(source_key) is not str or type(destination_key) is not str
                    or source_key not in keys or destination_key not in keys
                    or source_key == destination_key or source_key in seen_sources):
                raise ValueError("route references undesignated/self/duplicate-source conversations")
            seen_sources.add(source_key)
            pairs.append((keys.index(source_key), keys.index(destination_key)))
        return tuple(pairs)

    def stop(self, reason: str = "owner_stop") -> None:
        if self.active:
            self.active = False
            self.status_reason = reason
            self.core.stop()
        self._deferred.clear()
        self.transport.stop(self.session_id, reason)

    def status(self) -> dict:
        """Visible privacy-safe status; never returns conversation text."""
        try:
            remote = self.transport.status(self.session_id)
        except Exception:
            remote = {}
        now = self.clock()
        valid_clock = type(now) in (int, float) and math.isfinite(now)
        expired = valid_clock and now >= self.expires_at
        live = self.active and isinstance(remote, dict) and self._transport_state_ready() and valid_clock and not expired
        if live:
            reason = self.status_reason
        elif expired:
            reason = "session_expired"
        elif not self.active:
            reason = self.status_reason
        elif isinstance(remote, dict):
            remote_state = remote.get("state")
            reason = remote.get("reason", str(remote_state).lower() if remote_state else "transport_not_armed")
        else:
            reason = "transport_status_unavailable"
        designated = [(self.bindings[src].conversation_key, self.bindings[dst].conversation_key)
                      for src, dst in sorted(self.routes.items())]
        inventory = self._engine_route_inventory()
        route_states = [(pair, self._route_judgment_state(pair, inventory)) for pair in designated]
        effective = [list(pair) for pair, state in route_states if state in {"legacy", "accepted", "unverified"}]
        deferred = [{"source_conversation_key": entry.context.source_conversation_key,
                     "destination_conversation_key": entry.context.other_conversation_key,
                     "attempts": entry.attempts, "parts_judged": entry.parts,
                     "started_at": entry.started_at}
                    for binding in self.bindings
                    if (entry := self._deferred.get(binding.binding_id)) is not None]
        return {
            "session_id": self.session_id,
            "state": "ARMED" if live else ("EXPIRED" if expired else "STOPPED"),
            "reason": reason,
            "expires_at": self.expires_at,
            "processed_messages": self.core.count,
            "pending_proposals": sum(1 for key in self.core.proposals if key not in self.core.sent),
            "deferred_message_count": len(deferred),
            "deferred_judgments": deferred,
            "deferred_reason": self._deferred_terminal_reason or ("judge_deferred" if deferred else ""),
            "max_deferred_attempts": self.policy.max_deferred_attempts,
            "deferred_timeout_seconds": self.policy.deferred_timeout_seconds,
            "semantic_judgment_available": self.semantic_judgment_available,
            "semantic_judgment_status": self.semantic_judgment_status,
            "judgment_engine_available": self.judgment_engine_available,
            "judgment_mode": self.judgment_mode,
            "owner_instructions_id": (self.policy.owner_instructions.instruction_id
                                     if self.policy.owner_instructions else None),
            "owner_instructions_sha256": (self.policy.owner_instructions.digest
                                          if self.policy.owner_instructions else None),
            "binding_count": len(self.bindings),
            "route_count": len(effective),
            "designated_route_count": len(designated),
            "participants": [b.conversation_key for b in self.bindings],
            "routes": effective,
            "designated_routes": [list(pair) for pair in designated],
            "judgment_routes": [list(pair) for pair, state in route_states if state == "accepted"],
            "refused_judgment_routes": [list(pair) for pair, state in route_states if state == "refused"],
            "unverified_judgment_routes": [list(pair) for pair, state in route_states
                                           if state in {"unverified", "invalid"}],
            "judgment_route_states": [{"source": pair[0], "destination": pair[1], "state": state}
                                      for pair, state in route_states],
            "max_participants": self.policy.max_participants,
            "auto_add_authorized": self.policy.auto_add_authorized is True,
        }

    def _engine_route_inventory(self):
        """None = legacy/no inventory; 'invalid' = capability failed; set = authoritative."""
        engine = self.policy.judgment_engine
        if engine is None:
            return None
        try:
            capability = getattr(engine, "routes", None)
            if callable(capability):
                raw = capability()
            elif type(capability) in (tuple, list, set, frozenset):
                raw = capability
            else:
                return None
            if type(raw) not in (tuple, list, set, frozenset):
                return "invalid"
            routes = set()
            for pair in raw:
                if (type(pair) not in (tuple, list) or len(pair) != 2
                        or any(type(key) is not str or not key or len(key) > 512 for key in pair)
                        or pair[0] == pair[1] or tuple(pair) in routes):
                    return "invalid"
                routes.add(tuple(pair))
            return routes
        except Exception:
            return "invalid"

    def _route_judgment_state(self, pair, inventory=None):
        if self.policy.judgment_engine is None:
            return "legacy"
        if inventory == "invalid":
            return "invalid"
        if inventory is not None:
            return "accepted" if pair in inventory else "refused"
        return self._route_judgment_results.get(pair, "unverified")

    def _notify_engine_routes(self, pairs) -> None:
        """Apply new owner-designated routes; never equate False with refusal
        when the judge's inventory proves the pair already exists."""
        engine = self.policy.judgment_engine
        if engine is None or not pairs:
            return
        fn = getattr(engine, "add_route", None)
        if not callable(fn):
            return
        for source_key, destination_key in pairs:
            pair = (source_key, destination_key)
            try:
                outcome = fn(source_key, destination_key)
            except Exception as exc:
                self.stop("judge_route_apply_failed")
                raise PermissionError("judgment engine refused an authorized route") from exc
            if outcome is not None and type(outcome) is not bool:
                self.stop("judge_route_apply_invalid")
                raise PermissionError("judgment engine returned invalid route evidence")
            inventory = self._engine_route_inventory()
            if inventory == "invalid":
                self.stop("judge_route_state_invalid")
                raise PermissionError("judgment engine route inventory is invalid")
            if inventory is not None:
                state = "accepted" if pair in inventory else "refused"
            elif outcome is True:
                state = "accepted"
            elif outcome is False:
                state = ("accepted" if self._route_judgment_results.get(pair) == "accepted"
                         else "refused")
            else:
                state = self._route_judgment_results.get(pair, "unverified")
            self._route_judgment_results[pair] = state

    def _baseline(self, binding) -> int:
        """Page one binding's existing history to its stable cursor.

        Never replays old messages. Any failure stops the whole session
        (fail closed) and raises PermissionError.
        """
        cursor = 0
        for _ in range(self.policy.max_read_pages):
            try:
                page = self.transport.read(binding, after_node_id=cursor)
            except Exception as exc:
                self.stop("bootstrap_read_outcome_unknown")
                raise PermissionError("cannot establish baseline read state") from exc
            if getattr(page, "ok", False) is not True:
                self.stop("bootstrap_read_failed")
                raise PermissionError("cannot establish a complete read baseline")
            messages = getattr(page, "messages", None)
            next_cursor = getattr(page, "next_cursor", None)
            if not isinstance(messages, tuple) or type(next_cursor) is not int or next_cursor < cursor:
                self.stop("bootstrap_schema_invalid")
                raise PermissionError("invalid transport read contract")
            prior_id = cursor
            for row in messages:
                if (not self._valid_row(row, allow_incomplete=False)
                        or row["node_id"] <= prior_id):
                    self.stop("bootstrap_metadata_unverified")
                    raise PermissionError("read adapter lacks verified complete message metadata")
                prior_id = row["node_id"]
            if messages and next_cursor != prior_id:
                self.stop("bootstrap_cursor_invalid")
                raise PermissionError("read cursor does not match last stable message ID")
            cursor = next_cursor
            if not messages:
                break
        else:
            self.stop("bootstrap_page_cap")
            raise PermissionError("history baseline exceeded bounded pagination")
        return cursor

    def _rebuild_rules(self) -> None:
        """Re-derive core SessionRules from current bindings/routes."""
        self.expires_at = min(b.expires_at for b in self.bindings)
        tabs = tuple(TabIdentity(str(b.tab_id), b.binding_id) for b in self.bindings)
        tab_routes = tuple((tabs[src], tabs[dst])
                             for src, dst in sorted(self.routes.items()))
        self.core.rules = SessionRules(
            self.session_id, tabs, self.policy.max_messages,
            self.policy.max_per_minute, self.expires_at, routes=tab_routes)

    def discover_tabs(self) -> list[dict]:
        """Content-free enumeration of accessible tabs, if the transport
        supports discovery. Discovery NEVER designates: a discovered
        tab becomes a participant only via an explicit owner
        ``add_target`` call. Raises PermissionError when unsupported."""
        fn = getattr(self.transport, "list_tabs", None) or getattr(self.transport, "discover_tabs", None)
        if not callable(fn):
            raise PermissionError("transport tab discovery is unavailable")
        try:
            import inspect as _inspect
            arity = len([prm for prm in _inspect.signature(fn).parameters.values()
                         if prm.kind in (prm.POSITIONAL_ONLY, prm.POSITIONAL_OR_KEYWORD)
                         and prm.default is prm.empty])
        except (TypeError, ValueError):
            arity = 1
        try:
            raw = fn(self.session_id) if arity else fn()
        except Exception as exc:
            raise PermissionError("transport tab discovery failed") from exc
        if type(raw) not in (list, tuple):
            raise PermissionError("transport tab discovery malformed")
        found = []
        for entry in raw:
            def field(name, _entry=entry):
                return _entry.get(name) if isinstance(_entry, dict) else getattr(_entry, name, None)
            tab_id = field("tab_id")
            if type(tab_id) is not int or tab_id < 0:
                raise PermissionError("transport tab discovery malformed")
            found.append({
                "tab_id": tab_id,
                "origin": field("origin") if type(field("origin")) is str else None,
                "conversation_key": field("conversation_key")
                if type(field("conversation_key")) is str else None,
                "window_id": field("window_id") if type(field("window_id")) in (str, int) else None,
                "window_known": field("window_known") if type(field("window_known")) is bool else None,
                "profile_id": field("profile_id") if type(field("profile_id")) in (str, int) else None,
            })
        return found

    def sync_authorized_tabs(self) -> dict:
        """Add every transport-proven tab inside the owner's designated
        window/profile under the arm-time route template.

        Authorization was given at arm time (policy window/profile +
        route template) — no per-tab approval. A tab joins only when
        the transport proves its window/profile matches the designated
        one (unknown window identity never joins), it carries reliable
        origin/conversation identity, and a template route applies.
        Skips are transparent in the returned summary; the session
        itself only stops on designation/identity failures (fail
        closed), exactly as add_target does.
        """
        if not self.active:
            raise PermissionError("session is not active")
        if self.policy.auto_add_authorized is not True:
            raise PermissionError("owner auto-add authorization was not configured at arm time")
        summary = {"added": [], "skipped": []}
        for entry in self.discover_tabs():
            tab_id = entry["tab_id"]
            keys = [b.conversation_key for b in self.bindings]
            if tab_id in {b.tab_id for b in self.bindings}:
                summary["skipped"].append({"tab_id": tab_id, "reason": "already_participant"})
                continue
            if (self.policy.max_participants is not None
                    and len(self.bindings) >= self.policy.max_participants):
                summary["skipped"].append({"tab_id": tab_id, "reason": "participant_cap_reached"})
                continue
            if self.policy.authorized_window_id is not None:
                if entry["window_known"] is False or entry["window_id"] is None:
                    summary["skipped"].append({"tab_id": tab_id, "reason": "window_identity_unavailable"})
                    continue
                if not _identity_matches(entry["window_id"], self.policy.authorized_window_id):
                    summary["skipped"].append({"tab_id": tab_id, "reason": "outside_designated_window"})
                    continue
            if self.policy.authorized_profile_id is not None:
                if entry["profile_id"] is None:
                    summary["skipped"].append({"tab_id": tab_id, "reason": "profile_identity_unavailable"})
                    continue
                if not _identity_matches(entry["profile_id"], self.policy.authorized_profile_id):
                    summary["skipped"].append({"tab_id": tab_id, "reason": "outside_designated_profile"})
                    continue
            if not entry["origin"] or not entry["conversation_key"]:
                summary["skipped"].append({"tab_id": tab_id, "reason": "identity_incomplete"})
                continue
            if entry["conversation_key"] in keys:
                summary["skipped"].append({"tab_id": tab_id, "reason": "conversation_already_designated"})
                continue
            route_to = self.policy.auto_route_to if self.policy.auto_route_to in keys else None
            route_from = None
            if self.policy.auto_route_from in keys:
                source_index = keys.index(self.policy.auto_route_from)
                if source_index not in self.routes:
                    route_from = self.policy.auto_route_from
            if route_to is None and route_from is None:
                summary["skipped"].append({"tab_id": tab_id, "reason": "no_applicable_route_template"})
                continue
            target = ConversationTarget(
                tab_id, entry["origin"], entry["conversation_key"],
                window_id=self.policy.authorized_window_id,
                profile_id=self.policy.authorized_profile_id)
            try:
                self.add_target(target, route_to=route_to, route_from=route_from)
            except ValueError as exc:
                summary["skipped"].append({"tab_id": tab_id, "reason": f"refused:{exc}"})
                continue
            summary["added"].append({"tab_id": tab_id,
                                     "conversation_key": entry["conversation_key"]})
        inventory = self._engine_route_inventory()
        route_states = []
        for source_index, destination_index in sorted(self.routes.items()):
            pair = (self.bindings[source_index].conversation_key,
                    self.bindings[destination_index].conversation_key)
            route_states.append((pair, self._route_judgment_state(pair, inventory)))
        summary["judgment_route_states"] = [
            {"source": pair[0], "destination": pair[1], "state": state}
            for pair, state in route_states]
        summary["refused_judgment_routes"] = [list(pair) for pair, state in route_states
                                               if state == "refused"]
        return summary

    def add_target(self, target: ConversationTarget, *, route_to: str | None = None,
                   route_from: str | None = None) -> int:
        """Owner-explicitly add one conversation participant mid-session.

        ``route_to`` names an existing destination conversation for the
        NEW tab's outgoing route; ``route_from`` names an existing
        source conversation that will newly route TO the new tab (its
        source must not already have a route). At least one is required.
        The new tab's history is baselined (never replayed); every
        failure stops the session fail-closed. Returns the new index.
        """
        if not self.active:
            raise PermissionError("session is not active")
        if type(target) is not ConversationTarget:
            raise ValueError("target must be a ConversationTarget")
        if (type(target.tab_id) is not int or target.tab_id < 0
                or type(target.origin) is not str or not target.origin
                or type(target.conversation_key) is not str or not target.conversation_key):
            raise ValueError("target identity must be explicit and well-formed")
        if route_to is None and route_from is None:
            raise ValueError("an added tab needs an explicit route (route_to and/or route_from)")
        keys = [b.conversation_key for b in self.bindings]
        if target.tab_id in {b.tab_id for b in self.bindings} \
                or target.conversation_key in keys:
            raise ValueError("tab or conversation already designated")
        if (self.policy.max_participants is not None
                and len(self.bindings) >= self.policy.max_participants):
            raise ValueError("participant cap reached (policy max_participants; transparent refusal)")
        new_index = len(self.bindings)
        new_routes = dict(self.routes)
        if route_to is not None:
            if route_to not in keys:
                raise ValueError("route_to references an undesignated conversation")
            new_routes[new_index] = keys.index(route_to)
        if route_from is not None:
            if route_from not in keys:
                raise ValueError("route_from references an undesignated conversation")
            source_index = keys.index(route_from)
            if source_index in new_routes:
                raise ValueError("route source already has an outgoing route")
            new_routes[source_index] = new_index
        now = self.clock()
        if type(now) not in (int, float) or not math.isfinite(now):
            self.stop("invalid_clock")
            raise PermissionError("invalid session clock")
        try:
            outcome = self.transport.designate(
                self.session_id, target.tab_id, expected_origin=target.origin,
                expected_conversation_key=target.conversation_key,
                ttl_seconds=self.policy.ttl_seconds)
        except Exception as exc:
            self.stop("add_designation_outcome_unknown")
            raise PermissionError("transport designation outcome is unknown") from exc
        binding = getattr(outcome, "binding", None)
        if (getattr(outcome, "ok", False) is not True or binding is None
                or binding.session_id != self.session_id or binding.tab_id != target.tab_id
                or binding.origin != target.origin
                or binding.conversation_key != target.conversation_key
                or (target.window_id is not None
                    and not _identity_matches(getattr(binding, "window_id", None), target.window_id))
                or (target.profile_id is not None
                    and not _identity_matches(getattr(binding, "profile_id", None), target.profile_id))
                or not isinstance(binding.binding_id, str) or not binding.binding_id
                or binding.binding_id in {b.binding_id for b in self.bindings}
                or type(binding.expires_at) not in (int, float)
                or not math.isfinite(binding.expires_at) or binding.expires_at <= now
                or binding.expires_at > now + self.policy.ttl_seconds + 1):
            self.stop("add_binding_invalid")
            raise PermissionError("transport did not confirm exact scoped binding")
        cursor = self._baseline(binding)
        self.bindings = self.bindings + (binding,)
        self.cursors.append(cursor)
        self.routes = new_routes
        self._rebuild_rules()
        self._notify_engine_routes(
            [(self.bindings[src].conversation_key, self.bindings[dst].conversation_key)
             for src, dst in sorted(new_routes.items())
             if src == new_index or dst == new_index])
        if not self._transport_state_ready():
            self.stop("transport_not_armed")
            raise PermissionError("transport status does not confirm all immutable bindings")
        return new_index

    def remove_target(self, conversation_key: str, *, reason: str = "owner_removed") -> None:
        """Owner-explicitly disengage one participant.

        Requires transport release support (``release_binding`` or
        ``close_tab`` callable taking the binding); without it this
        refuses and leaves the session untouched — stop the session
        instead. Routes touching the removed tab are dropped; sources
        that routed to it become route-less (observed, never relayed).
        """
        keys = [b.conversation_key for b in self.bindings]
        if type(conversation_key) is not str or conversation_key not in keys:
            raise ValueError("conversation is not a designated participant")
        if len(self.bindings) <= 2:
            raise ValueError("cannot remove below two participants; stop the session instead")
        index = keys.index(conversation_key)
        release = getattr(self.transport, "release_binding", None) \
            or getattr(self.transport, "close_tab", None)
        if not callable(release):
            raise PermissionError("transport binding release is unavailable; stop the session instead")
        try:
            release(self.bindings[index])
        except Exception as exc:
            self.stop("release_outcome_unknown")
            raise PermissionError("transport release outcome is unknown") from exc
        removed_binding = self.bindings[index]
        self._deferred.pop(removed_binding.binding_id, None)
        for key, entry in list(self._deferred.items()):
            if entry.destination_binding_id == removed_binding.binding_id:
                self._deferred.pop(key)
        for pair in list(self._route_judgment_results):
            if conversation_key in pair:
                self._route_judgment_results.pop(pair)
        self.bindings = tuple(b for i, b in enumerate(self.bindings) if i != index)
        self.cursors.pop(index)
        remap = {old: new for new, old in enumerate(i for i in range(len(keys)) if i != index)}
        self.routes = {remap[src]: remap[dst] for src, dst in self.routes.items()
                       if src in remap and dst in remap}
        self._rebuild_rules()
        if not self._transport_state_ready():
            self.stop("transport_not_armed")
            raise PermissionError("transport status does not confirm remaining bindings")

    def _valid_row(self, row, *, allow_incomplete: bool) -> bool:
        if not isinstance(row, dict):
            return False
        # Explicit shared Z schema; missing or weakened provenance is refused.
        if (type(row.get("node_id")) is not int or row["node_id"] < 1
                or type(row.get("message_id")) is not str or not row["message_id"]
                or type(row.get("text")) is not str
                or type(row.get("speaker")) is not str
                or row.get("speaker") not in {"assistant", "owner", "user"}
                or row.get("metadata_verified") is not True
                or row.get("identity_stable") is not True
                or type(row.get("completion_state")) is not str
                or row.get("completion_state") not in {"complete", "streaming", "unknown"}
                or type(row.get("complete")) is not bool
                or row.get("complete") != (row.get("completion_state") == "complete")
                or type(row.get("state")) is not str
                or row.get("state") not in {"ready", "streaming", "unknown"}
                or type(row.get("truncated")) is not bool
                or type(row.get("relay_echo")) is not bool):
            return False
        if row["truncated"] or len(row["text"]) > self.policy.max_message_chars:
            return False
        return allow_incomplete or row["completion_state"] == "complete"

    def _transport_state_ready(self) -> bool:
        try:
            status = self.transport.status(self.session_id)
        except Exception:
            return False
        if (not isinstance(status, dict) or status.get("session_id") != self.session_id
                or status.get("state") != "ARMED"):
            return False
        if status.get("binding_count") != len(self.bindings):
            return False
        rows = [row for row in status.get("bindings", ()) if isinstance(row, dict)]
        expected = {(b.tab_id, b.conversation_key) for b in self.bindings}
        actual = {(row.get("tab_id"), row.get("conversation_key")) for row in rows}
        if actual != expected or len(rows) != len(self.bindings):
            return False
        # Durable-identity revalidation: tab_id alone is not identity.
        # When the transport surfaces binding_id / page_instance_id /
        # origin / window_id / profile_id in status rows, each must
        # match the trusted stored binding exactly (tab closed,
        # navigated, or re-designated under a new binding = mismatch).
        by_tab = {}
        for row in rows:
            if row.get("tab_id") in by_tab:
                return False
            by_tab[row.get("tab_id")] = row
        for binding in self.bindings:
            row = by_tab.get(binding.tab_id)
            if row is None:
                return False
            for key, expected_value in (
                    ("binding_id", binding.binding_id),
                    ("page_instance_id", getattr(binding, "page_instance_id", None)),
                    ("origin", binding.origin),
                    ("window_id", getattr(binding, "window_id", None)),
                    ("profile_id", getattr(binding, "profile_id", None))):
                if expected_value is not None and key in row and not _identity_matches(row[key], expected_value):
                    return False
        return True

    # Shared long-message evidence interface (see ScopedRelayTransport):
    # per-destination-binding query when available, transport enforcement
    # otherwise. Global evidence attributes are never trusted.
    _PORTION_CHARS = 2000

    @staticmethod
    def _portion_plan_count(text: str, capacity) -> int:
        """Expected receipt part count from THE canonical portion plan.

        Canonical contract (Z PR #230 head, pinned by manager):
        ``assistant.browser_link.contract.portion_plan`` — one draft
        when a known capacity covers the text, else ordered fixed-size
        code-point portions at ``min(capacity, 2000)`` whose count is
        exactly ``ceil(len / portion_size)``. Where that function is
        importable O derives the count from it directly (same source,
        cannot diverge); otherwise the exactly-equivalent fixed-size
        formula is used. No newline-preferring split exists in this
        contract anymore.
        """
        plan = None
        try:
            from assistant.browser_link.contract import portion_plan
            plan = portion_plan(text, capacity)
        except Exception:
            plan = None
        if plan is not None:
            return len(plan)
        size = min(OwnerScopedRelay._PORTION_CHARS, capacity) \
            if type(capacity) is int and capacity >= 1 else OwnerScopedRelay._PORTION_CHARS
        return -(-len(text) // size) if text else 1

    def _long_evidence_decision(self, destination_index: int, text_len: int):
        """Decide the send strategy for one destination binding.

        Returns ``(portion_consent, detail, effective_capacity, queried)``:
        ``detail`` is None when a send may proceed (``portion_consent``
        True only for verified multi-portion sends), else the pause
        detail and nothing is sent. A KNOWN destination capacity is
        enforced at every size — including below 2000 chars: text over
        the verified capacity goes to ordered portions (each no larger
        than ``min(2000, capacity)``, enforced by the transport and
        receipt-checked here) only with owner consent and verified
        continuation, never truncated. With no contrary evidence the
        effective capacity is the shared 2000-char portion size, so
        ordinary short relays are unaffected. Enforcement-path
        transports (register but no query) decide inside ``send`` from
        their registry and the coordinator verifies the receipt.
        """
        binding = self.bindings[destination_index]
        query = getattr(self.transport, "long_message_evidence", None)
        if callable(query):
            try:
                evidence = query(binding)
            except Exception:
                evidence = "invalid"
            if evidence is not None and type(evidence) is not dict:
                return None, "long_evidence_unverified", self._PORTION_CHARS, True
            capacity = None
            continuation = False
            # Only evidence-bearing dicts get full validation; an absent
            # or shape-less result means no contrary evidence (short
            # relays flow, long sends still need verified continuation).
            bearing = evidence is not None and any(
                key in evidence for key in (
                    "single_draft_max_chars", "single_draft_capacity_chars",
                    "continuation_verified", "session_stopped"))
            if bearing:
                # Joint Z shape: identity from the trusted stored binding
                # (binding_id + expires_at exact), capacity under either
                # coordinated key name, literal-bool flags only.
                now = self.clock()
                expires_at = evidence.get("expires_at")
                if (evidence.get("binding_id") != getattr(binding, "binding_id", None)
                        or type(expires_at) not in (int, float)
                        or not math.isfinite(expires_at)
                        or expires_at <= now
                        or expires_at != binding.expires_at):
                    return None, "long_evidence_unverified", self._PORTION_CHARS, True
                for key, expected in (("session_id", self.session_id),
                                      ("tab_id", binding.tab_id),
                                      ("conversation_key", binding.conversation_key)):
                    if key in evidence and evidence[key] != expected:
                        return None, "long_evidence_unverified", self._PORTION_CHARS, True
                stopped = evidence.get("session_stopped", False)
                if type(stopped) is not bool or stopped:
                    return None, "long_evidence_unverified", self._PORTION_CHARS, True
                if "single_draft_max_chars" in evidence and "single_draft_capacity_chars" in evidence:
                    if evidence["single_draft_max_chars"] != evidence["single_draft_capacity_chars"]:
                        return None, "long_evidence_unverified", self._PORTION_CHARS, True
                    capacity = evidence["single_draft_max_chars"]
                elif "single_draft_max_chars" in evidence:
                    capacity = evidence["single_draft_max_chars"]
                else:
                    capacity = evidence.get("single_draft_capacity_chars")
                if capacity is not None and (
                        type(capacity) is not int or not 1 <= capacity <= 200_000):
                    return None, "long_evidence_unverified", self._PORTION_CHARS, True
                continuation = evidence.get("continuation_verified", False)
                if type(continuation) is not bool:
                    return None, "long_evidence_unverified", self._PORTION_CHARS, True
            effective = capacity if capacity is not None else self._PORTION_CHARS
            if text_len <= effective:
                return False, None, effective, True
            if not self.policy.allow_continuations:
                return None, "continuation_protocol_missing", effective, True
            if continuation:
                return True, None, effective, True
            return None, "continuation_unverified", effective, True
        if text_len <= self._PORTION_CHARS:
            return False, None, self._PORTION_CHARS, False
        if not self.policy.allow_continuations:
            return None, "continuation_protocol_missing", self._PORTION_CHARS, False
        if callable(getattr(self.transport, "register_long_message_evidence", None)):
            # Enforcement path: the transport consults its per-binding
            # registry inside send() and refuses unverified portions
            # pre-dispatch; the receipt checks below verify the outcome.
            return True, None, self._PORTION_CHARS, False
        return None, "continuation_unverified", self._PORTION_CHARS, False

    def _exact_owner_action(self, source_index: int, text: str) -> str | None:
        """Exact owner rules only; input text is compared as opaque bytes.

        Owner-authored wildcard rules (source "*") apply to any
        designated source — including tabs added after arming — but
        exact-source rules take precedence over wildcard rules, and a
        wildcard relay never overrides an exact-source hold/stop.
        """
        source = self.bindings[source_index].conversation_key
        digest = hashlib.sha256(text.encode("utf-8")).hexdigest()
        for wanted in (source, "*"):
            if wanted == "*" and source == "*":
                continue
            for rule in self.policy.owner_rules:
                if rule.source_conversation_key == wanted and (
                    rule.text_sha256 == digest
                    or (rule.text_sha256 is None and rule.action in {"hold", "stop"})
                ):
                    return rule.action
        return None

    def _owner_action(self, source_index: int, text: str) -> str:
        return self._exact_owner_action(source_index, text) or self.policy.default_action

    @staticmethod
    def _valid_judgment_decision(decision) -> bool:
        # Exact type plus field re-validation: a hostile/buggy engine may
        # bypass frozen-dataclass checks via object.__setattr__ or subclass.
        return (type(decision) is JudgmentDecision
                and type(decision.action) is str
                and decision.action in {"relay", "hold", "stop"}
                and type(decision.owner_input_required) is bool
                and type(decision.ambiguous) is bool
                and type(decision.reason_code) is str
                and _REASON_CODE.fullmatch(decision.reason_code) is not None)

    def _judgment_state_ok(self) -> bool:
        if not self.active or not self.core.active:
            return False
        now = self.clock()
        return (type(now) in (int, float) and math.isfinite(now)
                and now < self.expires_at and self._transport_state_ready())

    def _judgment_context(self, source_index: int, relay: Relay) -> JudgmentContext:
        return JudgmentContext(
            session_id=self.session_id,
            source_conversation_key=self.bindings[source_index].conversation_key,
            other_conversation_key=self.bindings[self.routes[source_index]].conversation_key,
            message_id=relay.source_message_id,
            text_sha256=hashlib.sha256(relay.text.encode("utf-8")).hexdigest(),
            text=relay.text,
            instructions=self.policy.owner_instructions,
        )

    def _judgment_action(self, source_index: int, relay: Relay,
                         context: JudgmentContext | None = None) -> tuple[str, str]:
        """Run the injected judgment engine and narrow its output.

        Returns ``(action, stop_detail)``. Every failure path is a hold;
        only an explicitly resumable ``judge_deferred`` with positive
        engine progress leaves the session alive. Nothing here can pick a
        destination, alter ``relay.text``, or extend caps/expiry. The
        engine is synchronous: a timeout is detected from the session
        clock after return (there is no safe preemption of trusted code),
        and authorization/transport state is rechecked before and after.
        """
        engine = self.policy.judgment_engine
        if engine is None or not self._judgment_state_ok():
            return "hold", "judgment_state_changed"
        before = self.clock()
        try:
            if context is None:
                context = self._judgment_context(source_index, relay)
        except Exception:
            self.core._record("judgment", "judgment_invalid")
            return "hold", "judgment_invalid"
        try:
            decision = engine.decide(context)
        except Exception:
            self.core._record("judgment", "judgment_unavailable")
            return "hold", "judgment_unavailable"
        if not self._valid_judgment_decision(decision):
            self.core._record("judgment", "judgment_invalid")
            return "hold", "judgment_invalid"
        self.core._record("judgment", decision.reason_code)
        if not self._judgment_state_ok():
            return "hold", "judgment_state_changed"
        after = self.clock()
        if (type(before) not in (int, float) or not math.isfinite(before)
                or type(after) not in (int, float) or not math.isfinite(after)
                or after - before > self.policy.judgment_timeout_seconds):
            return "hold", "judgment_timeout"
        if decision.action == "stop":
            return "stop", "judgment_stop"
        if decision.owner_input_required or _requires_owner_input(relay.text):
            return "hold", "owner_input_required"
        if _requests_sensitive(relay.text):
            return "hold", "sensitive_request"
        if decision.ambiguous:
            return "hold", "judgment_ambiguous"
        if decision.action == "hold":
            if decision.reason_code == "judge_route":
                pair = (context.source_conversation_key, context.other_conversation_key)
                self._route_judgment_results[pair] = "refused"
                return "hold", "judge_route"
            if decision.reason_code == "judge_deferred":
                return "hold", "judge_deferred"
            if decision.reason_code == "judge_no_budget":
                pending = self._deferred.get(relay.source.session_nonce)
                if pending is not None and pending.relay == relay:
                    # C reports no_budget when a subsequent call starts
                    # with zero quota. Existing positive progress is still
                    # resumable; do not restart it or silently discard it.
                    return "hold", "judge_deferred"
            return "hold", "judgment_hold"
        if decision.reason_code == "judge_deferred":
            return "hold", "judgment_invalid"  # a deferral can never authorize a send
        return "relay", ""

    def _decide_action(self, source_index: int, relay: Relay,
                       context: JudgmentContext | None = None) -> tuple[str, str]:
        """Precedence: exact owner hold/stop > judge route gate > judgment
        path > exact owner relay > legacy default. No rule can override a
        route the judge explicitly refused; text never chooses a destination."""
        exact = self._exact_owner_action(source_index, relay.text)
        if exact in {"hold", "stop"}:
            return exact, f"owner_rule_{exact}"
        if self.policy.judgment_engine is not None:
            pair = (self.bindings[source_index].conversation_key,
                    self.bindings[self.routes[source_index]].conversation_key)
            route_state = self._route_judgment_state(pair, self._engine_route_inventory())
            if route_state in {"refused", "invalid"}:
                return "hold", "judge_route"
            if exact == "relay":
                if _requires_owner_input(relay.text):
                    return "hold", "owner_input_required"
                if _requests_sensitive(relay.text):
                    return "hold", "sensitive_request"
                return "relay", ""
            return self._judgment_action(source_index, relay, context)
        action = exact or self.policy.default_action
        return action, "" if action == "relay" else f"owner_rule_{action}"

    def _deferred_progress(self, context: JudgmentContext) -> int | None:
        """A missing/invalid capability cannot prove continuation progress."""
        engine = self.policy.judgment_engine
        getter = getattr(engine, "deferred_parts", None)
        if not callable(getter):
            return None
        before = self.clock()
        if type(before) not in (int, float) or not math.isfinite(before):
            return None
        try:
            parts = getter(context)
        except Exception:
            return None
        after = self.clock()
        if (type(parts) is not int or parts < 0 or not self._judgment_state_ok()
                or type(after) not in (int, float) or not math.isfinite(after)
                or after < before or after - before > self.policy.judgment_timeout_seconds):
            return None
        return parts

    def _pending_progress(self, entry: _DeferredJudgment) -> str:
        """Refresh only known progress; a vanished or regressed part is final."""
        parts = self._deferred_progress(entry.context)
        if parts is None:
            return "deferred_progress_invalid"
        if parts == 0:
            return "deferred_no_progress"
        if parts < entry.parts:
            return "deferred_progress_regressed"
        entry.parts = parts
        return ""

    def _end_deferred(self, reason: str, processed: int) -> RelayTick:
        # Keep the Z loop's established detail; inactive + that detail is
        # explicitly nonresumable there. O status records the precise cause.
        self._deferred_terminal_reason = reason
        self.stop(reason)
        return RelayTick("paused", processed, "judge_deferred")

    def _deferred_expired(self, entry: _DeferredJudgment, now: float) -> bool:
        return (now - entry.started_at >= self.policy.deferred_timeout_seconds
                or entry.attempts >= self.policy.max_deferred_attempts)

    def poll_once(self) -> RelayTick:
        if not self.active:
            return RelayTick("stopped", detail=self.status_reason)
        now = self.clock()
        if type(now) not in (int, float) or not math.isfinite(now) or now < self.core.last_clock:
            self.stop("invalid_clock")
            return RelayTick("paused", detail="invalid_clock")
        if now >= self.expires_at:
            self.stop("expired")
            return RelayTick("expired")
        if not self._transport_state_ready():
            self.stop("transport_not_armed")
            return RelayTick("paused", detail="transport_not_armed")
        processed = 0
        any_waiting = False
        deferred_this_tick = False
        for source_index, binding in enumerate(self.bindings):
            waiting = False
            if not self.active:
                # Stop raced another route's dispatch in this same tick.
                return RelayTick("stopped", processed, self.status_reason)
            pending = self._deferred.get(binding.binding_id)
            if pending is not None and now - pending.started_at >= self.policy.deferred_timeout_seconds:
                return self._end_deferred("deferred_timeout", processed)
            cursor = self.cursors[source_index]
            for _ in range(self.policy.max_read_pages):
                try:
                    page = self.transport.read(binding, after_node_id=cursor)
                except Exception:
                    self.stop("read_outcome_unknown")
                    return RelayTick("paused", processed, "read_outcome_unknown")
                if getattr(page, "ok", False) is not True:
                    self.stop("read_failed")
                    return RelayTick("paused", processed, "read_failed")
                rows, next_cursor = getattr(page, "messages", None), getattr(page, "next_cursor", None)
                if not isinstance(rows, tuple) or type(next_cursor) is not int or next_cursor < cursor:
                    self.stop("read_schema_invalid")
                    return RelayTick("paused", processed, "read_schema_invalid")
                if not rows:
                    if next_cursor != cursor:
                        self.stop("cursor_without_rows")
                        return RelayTick("paused", processed, "cursor_without_rows")
                    if pending is not None:
                        reason = self._pending_progress(pending)
                        if reason:
                            return self._end_deferred(reason, processed)
                    break
                row_ids = [row.get("node_id") if isinstance(row, dict) else None for row in rows]
                if (any(type(node_id) is not int for node_id in row_ids)
                        or row_ids != sorted(row_ids) or next_cursor != row_ids[-1]
                        or row_ids[0] <= cursor):
                    self.stop("cursor_or_identity_invalid")
                    return RelayTick("paused", processed, "cursor_or_identity_invalid")
                for row in rows:
                    if not self._valid_row(row, allow_incomplete=True):
                        self.stop("untrusted_or_truncated_message")
                        return RelayTick("paused", processed, "untrusted_or_truncated_message")
                    if row["node_id"] <= cursor:
                        self.stop("nonmonotonic_message_id")
                        return RelayTick("paused", processed, "nonmonotonic_message_id")
                    if row["completion_state"] == "unknown":
                        self.stop("unknown_completion_state")
                        return RelayTick("paused", processed, "unknown_completion_state")
                    if row["completion_state"] == "streaming":
                        # Keep cursor before this row so the next read can
                        # observe its completed version; never dispatch
                        # partial content. Completion evidence comes from
                        # the transport row itself (no fixed delay); other
                        # independent routes still process this tick.
                        self.cursors[source_index] = cursor
                        if pending is not None:
                            reason = self._pending_progress(pending)
                            if reason:
                                return self._end_deferred(reason, processed)
                        waiting = True
                        any_waiting = True
                        break
                    observation_now = self.clock()
                    if (type(observation_now) not in (int, float) or not math.isfinite(observation_now)
                            or observation_now < self.core.last_clock):
                        self.stop("invalid_clock")
                        return RelayTick("paused", processed, "invalid_clock")
                    pending = self._deferred.get(binding.binding_id)
                    retry = pending is not None
                    revised = False
                    context = None
                    if pending is not None:
                        if row["message_id"] != pending.relay.source_message_id:
                            return self._end_deferred("deferred_source_changed", processed)
                        if row["speaker"] != "assistant" or row["relay_echo"]:
                            return self._end_deferred("deferred_identity_changed", processed)
                        destination_index = self.routes.get(source_index)
                        if (destination_index is None
                                or self.bindings[destination_index].binding_id != pending.destination_binding_id):
                            return self._end_deferred("deferred_route_changed", processed)
                        if self._deferred_expired(pending, observation_now):
                            reason = ("deferred_timeout" if observation_now - pending.started_at
                                      >= self.policy.deferred_timeout_seconds else "deferred_attempts_exhausted")
                            return self._end_deferred(reason, processed)
                        if row["text"] != pending.relay.text:
                            # A completed edit under the same ID has never been
                            # sent. Retire its old proposal and judge the exact
                            # new body from part one; the ID's retry budget stays.
                            relay = self.core.revise_deferred(pending.relay, row["text"],
                                                              now=observation_now)
                            if relay is None:
                                return self._end_deferred("deferred_identity_changed", processed)
                            pending.relay = relay
                            pending.parts = 0
                            pending.node_id = row["node_id"]
                            try:
                                pending.context = self._judgment_context(source_index, relay)
                            except Exception:
                                return self._end_deferred("deferred_context_invalid", processed)
                            revised = True
                        else:
                            relay = pending.relay
                            pending.node_id = row["node_id"]
                        context = pending.context
                        if not revised:
                            reason = self._pending_progress(pending)
                            if reason:
                                return self._end_deferred(reason, processed)
                        pending.attempts += 1
                    else:
                        observed = Observation(
                            tab=self.core.rules.tabs[source_index], text=row["text"],
                            observed_at=observation_now, message_id=row["message_id"],
                            speaker=row["speaker"], complete=row["complete"],
                            state=row["state"], relay_echo=row["relay_echo"],
                            metadata_verified=True, identity_stable=True,
                        )
                        decision = self.core.observe(observed, now=observation_now)
                        if decision.status == "paused":
                            cursor = row["node_id"]
                            self.cursors[source_index] = cursor
                            self.stop(decision.pause.value if decision.pause else "judgment_pause")
                            return RelayTick("paused", processed, self.status_reason)
                        processed += 1
                        if decision.status != "relay-ready":
                            cursor = row["node_id"]
                            self.cursors[source_index] = cursor
                            continue  # owner messages and exact echoes are non-routing data
                        relay = decision.relay
                        if self.policy.judgment_engine is not None:
                            try:
                                context = self._judgment_context(source_index, relay)
                            except Exception:
                                context = None  # exact rules may still decide; judgment validates below
                        # Keep cursor before a relay-ready row until judgment is final.
                    action, action_detail = self._decide_action(source_index, relay, context)
                    if action == "hold" and action_detail == "judge_deferred":
                        if context is None:
                            return self._end_deferred("deferred_context_invalid", processed)
                        if pending is None:
                            destination_index = self.routes[source_index]
                            pending = _DeferredJudgment(relay, context,
                                                        self.bindings[destination_index].binding_id,
                                                        row["node_id"], observation_now)
                        reason = self._pending_progress(pending)
                        if reason:
                            return self._end_deferred(reason, processed)
                        self._deferred[binding.binding_id] = pending
                        after = self.clock()
                        if (type(after) not in (int, float) or not math.isfinite(after)
                                or after < observation_now):
                            return self._end_deferred("deferred_clock_invalid", processed)
                        if self._deferred_expired(pending, after):
                            reason = ("deferred_timeout" if after - pending.started_at
                                      >= self.policy.deferred_timeout_seconds else "deferred_attempts_exhausted")
                            return self._end_deferred(reason, processed)
                        deferred_this_tick = True
                        waiting = True
                        break  # FIFO for this source; independent routes still run
                    if retry:
                        processed += 1
                    if pending is not None:
                        self._deferred.pop(binding.binding_id, None)
                        pending = None
                    cursor = row["node_id"]
                    self.cursors[source_index] = cursor
                    if action == "hold":
                        if retry:
                            self._deferred_terminal_reason = action_detail
                        self.stop(action_detail)
                        return RelayTick("paused", processed, action_detail)
                    if action == "stop":
                        self.stop(action_detail)
                        return RelayTick("stopped", processed, action_detail)
                    if len(relay.text) > self.policy.max_message_chars:
                        self.stop("message_cap")
                        return RelayTick("paused", processed, "message_cap")
                    # Prefer ONE verified draft, decided from validated
                    # per-destination-binding long-message evidence (or
                    # the transport's own enforcement of that registry).
                    # Over-capacity text is never truncated; portions
                    # require owner consent + verified continuation.
                    destination_index = self.routes.get(source_index)
                    if destination_index is None:
                        self.stop("route_missing")
                        return RelayTick("paused", processed, "route_missing")
                    multi_portion, evidence_detail, effective_capacity, evidence_queried = self._long_evidence_decision(
                        destination_index, len(relay.text))
                    if evidence_detail is not None:
                        self.stop(evidence_detail)
                        return RelayTick("paused", processed, evidence_detail)
                    attempt_id = relay.proposal_id
                    if not self._transport_state_ready():
                        self.stop("transport_changed_before_send")
                        return RelayTick("paused", processed, "transport_changed_before_send")
                    if not self.core.claim_send(relay, now=self.clock(), state="ready"):
                        self.stop("claim_refused")
                        return RelayTick("paused", processed, "claim_refused")
                    try:
                        outcome = self.transport.send(
                            self.bindings[destination_index], relay.text,
                            attempt_id=attempt_id,
                            deadline_seconds=self.policy.send_deadline_seconds,
                            portion_consent=multi_portion,
                        )
                    except Exception:
                        self.core.fail_claim(relay)
                        self.stop("send_outcome_unknown")
                        return RelayTick("paused", processed, "send_outcome_unknown")
                    state = getattr(getattr(outcome, "state", None), "value", None)
                    if getattr(outcome, "attempt_id", None) != attempt_id:
                        self.core.fail_claim(relay)
                        self.stop("send_receipt_identity_mismatch")
                        return RelayTick("paused", processed, "send_receipt_identity_mismatch")
                    if state != "confirmed":
                        if getattr(outcome, "reason", None) == "continuation_unverified":
                            # Transport refused pre-dispatch: no verified
                            # continuation evidence for this binding.
                            self.core.fail_claim(relay)
                            self.stop("continuation_unverified")
                            return RelayTick("paused", processed, "continuation_unverified")
                        if state == "uncertain":
                            self.core.send_result(relay, confirmed=False, now=now)
                        else:
                            self.core.fail_claim(relay)
                            self.stop("send_not_confirmed")
                        if self.active:
                            self.stop("send_not_confirmed")
                        return RelayTick("paused", processed, "send_not_confirmed")
                    total = getattr(outcome, "parts_total", 1)
                    confirmed = getattr(outcome, "parts_confirmed", total)
                    if type(total) is not int or type(confirmed) is not int or confirmed != total:
                        self.core.fail_claim(relay)
                        self.stop("partial_batch_not_complete")
                        return RelayTick("paused", processed, "partial_batch_not_complete")
                    if not multi_portion and total != 1:
                        # One-draft evidence mismatch: the transport did
                        # not prove a single verified draft send.
                        self.core.fail_claim(relay)
                        self.stop("single_draft_evidence_invalid")
                        return RelayTick("paused", processed, "single_draft_evidence_invalid")
                    expected_parts = self._portion_plan_count(relay.text, effective_capacity)
                    if multi_portion and total != expected_parts and not (
                            total == 1 and not evidence_queried):
                        # Portion evidence mismatch: pieces were not split
                        # at the verified per-send limit.
                        self.core.fail_claim(relay)
                        self.stop("portion_evidence_invalid")
                        return RelayTick("paused", processed, "portion_evidence_invalid")
                    confirmed_at = self.clock()
                    if (type(confirmed_at) not in (int, float) or not math.isfinite(confirmed_at)
                            or confirmed_at >= self.expires_at or not self._transport_state_ready()):
                        self.core.fail_claim(relay)
                        self.stop("confirmation_state_changed")
                        return RelayTick("paused", processed, "confirmation_state_changed")
                    receipt = self.core.send_result(relay, confirmed=True, now=confirmed_at)
                    if receipt.status != "sent":
                        self.stop("confirmation_rejected")
                        return RelayTick("paused", processed, "confirmation_rejected")
                if waiting:
                    break
                # A short page may still be followed by more rows; request next page
                # until empty, but all cursors advance only over validated rows.
            else:
                self.stop("read_page_cap")
                return RelayTick("paused", processed, "read_page_cap")
        if deferred_this_tick:
            return RelayTick("paused", processed, "judge_deferred")
        if any_waiting and not processed:
            return RelayTick("waiting", processed, "source_streaming")
        if self._deferred:
            return RelayTick("paused", processed, "judge_deferred")
        return RelayTick("processed" if processed else "idle", processed)
