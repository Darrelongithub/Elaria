"""HR-C-4 judge wiring tests (Z-owned): daemon arming path with fakes.

The real C judge (`assistant.owner_judge`) and O coordinator
(`assistant.hands.core` new APIs) live on their lanes' branches; here
they are stubbed in sys.modules so the daemon wiring — config →
JudgeSettings → OwnerJudge(daemon router) → owner_judgment_policy →
OwnerScopedRelay.start — is exercised exactly as written, including
every refusal path. No fallback to unjudged relay anywhere.
"""

from __future__ import annotations

import asyncio
import json
import os
import sys
import types
from contextvars import ContextVar
from dataclasses import dataclass, field

import pytest

from assistant.config import Config, validate_config
from assistant.daemon import Daemon
from assistant.ipc import IpcPrincipal

GOOD_SETTINGS = {
    "provider": "known-provider",
    "model": "judge-model-1",
    "max_calls_per_day": 40,
    "timeout_seconds": 20,
}


def make_fake_owner_judge():
    mod = types.ModuleType("assistant.owner_judge")
    mod.calls = []
    mod.refuse_with = None

    @dataclass
    class JudgeSettings:
        provider: str
        model: str
        max_calls_per_day: int
        timeout_seconds: float

        def __post_init__(self):
            if self.provider != "known-provider":
                raise ValueError("judge provider must be a known provider other than Gemini")
            if type(self.model) is not str or not self.model or self.model != self.model.strip():
                raise ValueError("judge model must be one exact model name")
            if type(self.max_calls_per_day) is not int or not 1 <= self.max_calls_per_day <= 1000:
                raise ValueError("judge max_calls_per_day must be a whole number from 1 to 1000")
            if type(self.timeout_seconds) not in (int, float) or not 0 < self.timeout_seconds <= 60:
                raise ValueError("judge timeout_seconds must be above 0 and at most 60")

    @dataclass
    class OwnerJudge:
        router: object
        settings: object

        def __post_init__(self):
            if self.router is None or type(self.settings) is not JudgeSettings:
                raise TypeError("the judge needs the ProviderRouter and the owner's JudgeSettings")

    def owner_judgment_policy(judge, instructions, principal, routes, *, allow_new_routes=False, **limits):
        mod.calls.append({
            "judge": judge,
            "instructions": instructions,
            "principal": principal,
            "routes": routes,
            "allow_new_routes": allow_new_routes,
            "limits": limits,
        })
        if mod.refuse_with is not None:
            raise PermissionError(mod.refuse_with)
        return types.SimpleNamespace(kind="judged-policy", routes=routes, limits=limits)

    mod.JudgeSettings = JudgeSettings
    mod.OwnerJudge = OwnerJudge
    mod.owner_judgment_policy = owner_judgment_policy
    return mod


def make_fake_hands_core():
    mod = types.ModuleType("assistant.hands.core")
    mod.starts = []

    @dataclass(frozen=True)
    class InstructionClause:
        source_conversation_key: object = None
        condition: object = None
        action: object = None
        terms: tuple = ()

    @dataclass(frozen=True)
    class OwnerInstructions:
        instruction_id: object = None
        text: object = None
        clauses: tuple = ()
        digest: str = field(init=False, default="digest")

    @dataclass(frozen=True)
    class ConversationTarget:
        tab_id: object = None
        origin: object = None
        conversation_key: object = None
        window_id: object = None
        profile_id: object = None

    class OwnerScopedRelay:
        def __init__(self):
            self.stopped_with = None

        @classmethod
        def start(cls, transport, session_id, targets, policy, *, owner_armed, routes=()):
            relay = cls()
            mod.starts.append({
                "transport": transport,
                "session_id": session_id,
                "targets": targets,
                "policy": policy,
                "owner_armed": owner_armed,
                "routes": routes,
                "relay": relay,
            })
            return relay

        def stop(self, reason="owner_stop"):
            self.stopped_with = reason

    mod.InstructionClause = InstructionClause
    mod.OwnerInstructions = OwnerInstructions
    mod.ConversationTarget = ConversationTarget
    mod.OwnerScopedRelay = OwnerScopedRelay
    return mod


class StubModules:
    def __init__(self, judge_mod, hands_mod):
        self.judge_mod = judge_mod
        self.hands_mod = hands_mod
        self._saved = {}

    def __enter__(self):
        for name, mod in (("assistant.owner_judge", self.judge_mod),
                          ("assistant.hands.core", self.hands_mod)):
            self._saved[name] = sys.modules.get(name)
            if mod is None:
                sys.modules[name] = None
            else:
                sys.modules[name] = mod
        return self

    def __exit__(self, *exc):
        for name, old in self._saved.items():
            if old is None:
                sys.modules.pop(name, None)
            else:
                sys.modules[name] = old
        return False


class FakeTransport:
    def __init__(self, tabs=()):
        self._tabs = list(tabs)
        self.list_calls = []
        self.stopped = []

    def list_tabs(self, session_id):
        self.list_calls.append(session_id)
        return list(self._tabs)

    def stop(self, session_id):
        self.stopped.append(session_id)


def tab_desc(tab_id, key, *, window_id=None, window_known=False):
    return types.SimpleNamespace(
        tab_id=tab_id, conversation_key=key, window_id=window_id,
        window_known=window_known, profile_id=None, origin="https://arena.example",
    )


def make_daemon(*, settings=None, transport="fake", uid=None):
    daemon = Daemon.__new__(Daemon)
    cfg = dict(GOOD_SETTINGS if settings is None else settings)
    daemon.config = types.SimpleNamespace(judge_section=lambda: dict(cfg))
    daemon.provider_router = object()
    daemon._ipc_principal = ContextVar("test_ipc_principal", default=None)
    daemon.relay_transport = FakeTransport() if transport == "fake" else transport
    daemon._relay_sessions = {}
    principal = IpcPrincipal(pid=4242, uid=os.getuid() if uid is None else uid, gid=0)
    daemon._ipc_principal.set(principal)
    return daemon, principal


def arm_params(**over):
    params = {
        "session_id": "s1",
        "targets": [
            {"tab_id": 101, "origin": "https://arena.example", "conversation_key": "conv-a"},
            {"tab_id": 202, "origin": "https://arena.example", "conversation_key": "conv-b"},
        ],
        "instructions": {
            "instruction_id": "ins-1",
            "text": "Relay progress updates only.",
            "clauses": [
                {"source_conversation_key": "conv-a", "condition": "always",
                 "action": "relay", "terms": []}
            ],
        },
        "routes": [["conv-a", "conv-b"], ["conv-b", "conv-a"]],
    }
    params.update(over)
    return params


def run_arm(daemon, params):
    return asyncio.run(daemon._relay_arm(params))


# --------------------------------------------------------------- happy paths


def test_arm_happy_path_uses_daemon_router_and_owner_policy():
    judge_mod = make_fake_owner_judge()
    hands_mod = make_fake_hands_core()
    daemon, principal = make_daemon()
    with StubModules(judge_mod, hands_mod):
        out = run_arm(daemon, arm_params())
    assert out["ok"] is True and out["state"] == "armed" and out["targets"] == 2
    assert len(judge_mod.calls) == 1
    call = judge_mod.calls[0]
    assert call["judge"].router is daemon.provider_router  # counted once, in the daemon
    assert call["principal"] is principal  # SO_PEERCRED principal, never request data
    assert call["routes"] == (("conv-a", "conv-b"), ("conv-b", "conv-a"))
    assert call["instructions"].text == "Relay progress updates only."
    assert call["instructions"].clauses[0].source_conversation_key == "conv-a"
    assert len(hands_mod.starts) == 1
    start = hands_mod.starts[0]
    assert start["owner_armed"] is True
    assert start["routes"] == call["routes"]
    assert start["policy"].kind == "judged-policy"
    assert [t.conversation_key for t in start["targets"]] == ["conv-a", "conv-b"]


def test_arm_window_scoped_proven_routes_pass():
    judge_mod = make_fake_owner_judge()
    hands_mod = make_fake_hands_core()
    tabs = [
        tab_desc(101, "conv-a", window_id=7, window_known=True),
        tab_desc(202, "conv-b", window_id="7", window_known=True),
        tab_desc(303, "conv-c", window_id=9, window_known=True),
    ]
    daemon, _principal = make_daemon(transport=FakeTransport(tabs))
    with StubModules(judge_mod, hands_mod):
        out = run_arm(daemon, arm_params(window_id=7))
    assert out["ok"] is True, out
    assert judge_mod.calls[0]["limits"].get("authorized_window_id") == 7
    assert daemon.relay_transport.list_calls == ["s1"]


# --------------------------------------------------------------- refusals (no fallback)


def test_arm_refuses_non_owner_principal():
    judge_mod = make_fake_owner_judge()
    hands_mod = make_fake_hands_core()
    daemon, _principal = make_daemon(uid=os.getuid() + 1)
    with StubModules(judge_mod, hands_mod):
        out = run_arm(daemon, arm_params())
    assert out["ok"] is False
    assert "authenticated local owner" in out["error"]
    assert judge_mod.calls == [] and hands_mod.starts == []


def test_arm_refuses_missing_judge_config_key():
    judge_mod = make_fake_owner_judge()
    daemon, _principal = make_daemon(settings={**GOOD_SETTINGS, "model": None})
    with StubModules(judge_mod, make_fake_hands_core()):
        out = run_arm(daemon, arm_params())
    assert out["ok"] is False and "(judge_settings)" in out["error"]
    assert judge_mod.calls == []


def test_arm_refuses_invalid_settings_and_missing_router():
    judge_mod = make_fake_owner_judge()
    daemon, _p = make_daemon(settings={**GOOD_SETTINGS, "provider": "gemini"})
    with StubModules(judge_mod, make_fake_hands_core()):
        out = run_arm(daemon, arm_params())
    assert out["ok"] is False and "(judge_settings)" in out["error"]

    daemon2, _p2 = make_daemon()
    daemon2.provider_router = None
    with StubModules(make_fake_owner_judge(), make_fake_hands_core()):
        out2 = run_arm(daemon2, arm_params())
    assert out2["ok"] is False and "(judge_no_router)" in out2["error"]


def test_arm_refuses_when_judge_module_unavailable():
    daemon, _principal = make_daemon()
    with StubModules(None, make_fake_hands_core()):
        out = run_arm(daemon, arm_params())
    assert out["ok"] is False and "(judge_unavailable)" in out["error"]


def test_arm_policy_refusal_text_propagates_verbatim():
    judge_mod = make_fake_owner_judge()
    judge_mod.refuse_with = "the judge cannot run: no route for this pair (judge_route)"
    hands_mod = make_fake_hands_core()
    daemon, _principal = make_daemon()
    with StubModules(judge_mod, hands_mod):
        out = run_arm(daemon, arm_params())
    assert out == {"ok": False, "error": judge_mod.refuse_with}
    assert hands_mod.starts == []  # never started unjudged


def test_arm_window_scoped_unknown_window_refuses():
    judge_mod = make_fake_owner_judge()
    hands_mod = make_fake_hands_core()
    tabs = [tab_desc(101, "conv-a"), tab_desc(202, "conv-b")]  # window unknown
    daemon, _principal = make_daemon(transport=FakeTransport(tabs))
    with StubModules(judge_mod, hands_mod):
        out = run_arm(daemon, arm_params(window_id=7))
    assert out["ok"] is False and "(judge_route)" in out["error"]
    assert judge_mod.calls == []  # refused before the policy call


def test_arm_without_transport_refuses():
    daemon, _principal = make_daemon(transport=None)
    with StubModules(make_fake_owner_judge(), make_fake_hands_core()):
        out = run_arm(daemon, arm_params())
    assert out["ok"] is False and "(judge_unavailable)" in out["error"]


def test_arm_empty_params_is_clean_error_dict():
    daemon, _principal = make_daemon()
    with StubModules(make_fake_owner_judge(), make_fake_hands_core()):
        out = run_arm(daemon, {})
    assert isinstance(out, dict) and out["ok"] is False


def test_arm_duplicate_and_stop_lifecycle():
    judge_mod = make_fake_owner_judge()
    hands_mod = make_fake_hands_core()
    daemon, _principal = make_daemon()
    with StubModules(judge_mod, hands_mod):
        assert run_arm(daemon, arm_params())["ok"] is True
        again = run_arm(daemon, arm_params())
        assert again["ok"] is False and "already armed" in again["error"]
        stopped = asyncio.run(daemon._relay_stop({"session_id": "s1"}))
        assert stopped == {"ok": True, "session_id": "s1", "state": "stopped"}
        relay = hands_mod.starts[0]["relay"]
        assert relay.stopped_with == "owner_stop"
        assert daemon.relay_transport.stopped == ["s1"]
        missing = asyncio.run(daemon._relay_stop({"session_id": "s1"}))
        assert missing["ok"] is False and "unknown relay session" in missing["error"]


# --------------------------------------------------------------- config surface


def _bare_config(raw):
    cfg = object.__new__(Config)
    cfg.raw = raw
    return cfg


def test_config_judge_section_raw_no_defaults():
    cfg = _bare_config({"judge": dict(GOOD_SETTINGS)})
    assert cfg.judge_section() == {**GOOD_SETTINGS}
    empty = _bare_config({})
    assert empty.judge_section() == {
        "provider": None, "model": None,
        "max_calls_per_day": None, "timeout_seconds": None,
    }
    partial = _bare_config({"judge": {"provider": "p"}})
    assert partial.judge_section()["model"] is None


def test_validate_config_knows_judge_section():
    ok = validate_config(types.SimpleNamespace(raw={"judge": dict(GOOD_SETTINGS)}))
    assert not any("unknown section [judge]" in w for w in ok["warnings"]), ok
    bad_type = validate_config(types.SimpleNamespace(raw={"judge": "nope"}))
    assert any("[judge]" in e for e in bad_type["errors"]), bad_type
    extra = validate_config(types.SimpleNamespace(raw={"judge": {"bogus": 1}}))
    assert any("unknown key [judge] bogus" in w for w in extra["warnings"]), extra


def test_ownership_map_covers_judge_and_daemon_paths():
    root = os.path.join(os.path.dirname(__file__), "..")
    owners = json.load(open(os.path.join(root, "OWNERS.yaml")))
    assert "src/assistant/owner_judge.py" in owners["C"]
    for path in ("src/assistant/daemon.py", "src/assistant/config.py",
                 "src/assistant/ipc.py", "OWNERS.yaml"):
        assert path in owners["Z"], path
