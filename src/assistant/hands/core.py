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


@dataclass(frozen=True)
class TabIdentity:
    """Immutable, opaque identity assigned by trusted setup, never inferred from text."""
    tab_id: str
    session_nonce: str

    def __post_init__(self):
        if not self.tab_id or not self.session_nonce:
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
        if not self.session_id or len(self.tabs) != 2:
            raise ValueError("a session must explicitly bind exactly two tabs")
        if len(set(self.tabs)) != 2 or min(self.max_messages, self.max_per_minute) < 1:
            raise ValueError("invalid session limits or duplicate tab identity")
        if self.max_cost != 0 or self.allow_external_actions:
            raise ValueError("fixture relay cannot authorize cost or external actions")
        if self.expires_at <= 0:
            raise ValueError("an explicit expiry is required")


@dataclass(frozen=True)
class Observation:
    tab: TabIdentity
    text: str
    observed_at: float
    # Explicit adapter flags; absent/uncertain state pauses rather than guessing.
    state: str = "ready"
    ambiguous: bool = False


@dataclass(frozen=True)
class Relay:
    source: TabIdentity
    destination: TabIdentity
    text: str
    dedupe_key: str


@dataclass(frozen=True)
class Outcome:
    status: str
    relay: Relay | None = None
    pause: PauseReason | None = None


@dataclass
class Coordinator:
    """Small deterministic decision core suitable for fake tab/transport fixtures."""
    rules: SessionRules
    started_at: float
    active: bool = True
    records: list[dict[str, str]] = field(default_factory=list)
    seen: set[str] = field(default_factory=set)
    sent: set[str] = field(default_factory=set)
    uncertain: set[str] = field(default_factory=set)
    timestamps: list[float] = field(default_factory=list)
    count: int = 0
    _last_source: TabIdentity | None = None
    _turns: int = 0

    @classmethod
    def start(cls, rules: SessionRules, *, owner_armed: bool, now: float | None = None) -> "Coordinator":
        now = time.time() if now is None else now
        if not owner_armed:
            raise PermissionError("explicit owner arming is required")
        if now >= rules.expires_at:
            raise ValueError("cannot start an expired session")
        return cls(rules=rules, started_at=now)

    def stop(self) -> None:
        self.active = False
        self._record("stopped")

    def _record(self, event: str, key: str = "") -> None:
        # Never store message content, destinations supplied by a message, or prompts.
        self.records.append({"event": event, "key": key[:16]})

    def _pause(self, reason: PauseReason) -> Outcome:
        self.active = False
        self._record("paused", reason.value)
        return Outcome("paused", pause=reason)

    def observe(self, observation: Observation, *, now: float | None = None) -> Outcome:
        now = time.time() if now is None else now
        if not self.active:
            return Outcome("stopped", pause=PauseReason.STOPPED)
        if now >= self.rules.expires_at:
            return self._pause(PauseReason.EXPIRED)
        if observation.tab not in self.rules.tabs:
            return self._pause(PauseReason.UNKNOWN_TAB)
        if observation.ambiguous:
            return self._pause(PauseReason.AMBIGUOUS)
        if observation.state in {"login", "permission", "credential", "unknown"}:
            return self._pause(PauseReason.PROMPT if observation.state != "unknown" else PauseReason.SERVICE_CHANGED)
        if observation.state != "ready":
            return self._pause(PauseReason.SERVICE_CHANGED)
        if not isinstance(observation.text, str) or not observation.text:
            return self._pause(PauseReason.AMBIGUOUS)
        digest = hashlib.sha256(observation.text.encode("utf-8")).hexdigest()
        key = hashlib.sha256((observation.tab.session_nonce + ":" + digest).encode()).hexdigest()
        if key in self.seen:
            self._record("duplicate-observation", key)
            return Outcome("duplicate")
        # Never turn inbound text into rules, a tab identity, tool/action, or spending authority.
        lowered = observation.text.casefold()
        if any(token in lowered for token in ("change the rules", "new destination", "send to ", "password", "api key", "credential", "budget", "spend", "purchase", "pay")):
            return self._pause(PauseReason.BUDGET if any(token in lowered for token in ("budget", "spend", "purchase", "pay")) else PauseReason.RULE_CHANGE if "rule" in lowered else PauseReason.DESTINATION if "destination" in lowered or "send to " in lowered else PauseReason.PROMPT)
        self.seen.add(key)
        self.count += 1
        self.timestamps = [t for t in self.timestamps if now - t < 60]
        if self.count > self.rules.max_messages:
            return self._pause(PauseReason.LOOP_LIMIT)
        if len(self.timestamps) >= self.rules.max_per_minute:
            return self._pause(PauseReason.RATE_LIMIT)
        self.timestamps.append(now)
        if self._last_source is observation.tab:
            self._turns += 1
            if self._turns >= self.rules.max_messages:
                return self._pause(PauseReason.LOOP_LIMIT)
        else:
            self._last_source, self._turns = observation.tab, 1
        destination = next(tab for tab in self.rules.tabs if tab != observation.tab)
        self._record("observed", key)
        return Outcome("relay-ready", Relay(observation.tab, destination, observation.text, key))

    def claim_send(self, relay: Relay) -> bool:
        """Single-use claim before calling a transport; an ambiguous result is never retried."""
        if not self.active or relay.source not in self.rules.tabs or relay.destination not in self.rules.tabs:
            return False
        if relay.source == relay.destination or relay.dedupe_key in self.sent or relay.dedupe_key in self.uncertain:
            return False
        expected = next(tab for tab in self.rules.tabs if tab != relay.source)
        if relay.destination != expected:
            return False
        self.sent.add(relay.dedupe_key)
        self._record("send-claimed", relay.dedupe_key)
        return True

    def send_result(self, relay: Relay, *, confirmed: bool) -> Outcome:
        if relay.dedupe_key not in self.sent:
            return self._pause(PauseReason.SEND_UNCONFIRMED)
        if not confirmed:
            self.uncertain.add(relay.dedupe_key)
            return self._pause(PauseReason.SEND_UNCONFIRMED)
        self._record("send-confirmed", relay.dedupe_key)
        return Outcome("sent")

    def reconcile_restart(self, *, delivery_proven: bool) -> Outcome:
        """Restart cannot resume blindly; human/adapter must prove disposition first."""
        if self.sent and not delivery_proven:
            return self._pause(PauseReason.RESTART)
        return self._pause(PauseReason.RESTART)


class FakeTransport:
    """Test fixture only; simulates one send result and never contacts a service."""
    def __init__(self, *, confirm: bool = True):
        self.confirm = confirm
        self.deliveries: list[str] = []

    def send(self, coordinator: Coordinator, relay: Relay) -> Outcome:
        if not coordinator.claim_send(relay):
            return Outcome("refused")
        if self.confirm:
            self.deliveries.append(relay.dedupe_key)
        return coordinator.send_result(relay, confirmed=self.confirm)
