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

    def __post_init__(self):
        if not isinstance(self.session_id, str) or not self.session_id or type(self.tabs) is not tuple or len(self.tabs) != 2:
            raise ValueError("a session must explicitly bind exactly two tabs")
        if any(type(value) is not int for value in (self.max_messages, self.max_per_minute)):
            raise ValueError("limits must be integer values, not booleans or coerced numbers")
        if not (1 <= self.max_messages <= 10_000 and 1 <= self.max_per_minute <= 1_000):
            raise ValueError("session limits outside fixture bounds")
        if any(not isinstance(tab, TabIdentity) for tab in self.tabs) or len(set(self.tabs)) != 2:
            raise ValueError("invalid tab identities or duplicate tab identity")
        if type(self.max_cost) is not int or self.max_cost != 0 or type(self.allow_external_actions) is not bool or self.allow_external_actions:
            raise ValueError("fixture relay cannot authorize cost or external actions")
        if type(self.expires_at) not in (int, float) or not math.isfinite(self.expires_at) or self.expires_at <= 0:
            raise ValueError("expiry must be a finite positive timestamp")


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
        destination = next(tab for tab in self.rules.tabs if tab != observation.tab)
        proposal_id = secrets.token_hex(16)
        relay = Relay(observation.tab, destination, observation.text, proposal_id, observation.message_id)
        self.proposals[proposal_id] = relay
        self._record("observed", hashlib.sha256(observation.message_id.encode()).hexdigest())
        return Outcome("relay-ready", relay)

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
        expected = next(tab for tab in self.rules.tabs if tab != relay.source)
        if relay.destination != expected:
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
