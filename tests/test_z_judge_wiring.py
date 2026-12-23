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

from assistant.browser_link.storage import SQLiteSessionStorage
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

    def owner_judgment_policy(judge, instructions, principal, routes, *, allow_new_routes=False, allow_multipart=False, **limits):
        mod.calls.append({
            "judge": judge,
            "instructions": instructions,
            "principal": principal,
            "routes": routes,
            "allow_new_routes": allow_new_routes,
            "allow_multipart": allow_multipart,
            "limits": limits,
        })
        if mod.refuse_with is not None:
            raise PermissionError(mod.refuse_with)
        return types.SimpleNamespace(kind="judged-policy", routes=routes, limits=limits)

    mod.JudgeSettings = JudgeSettings
    mod.OwnerJudge = OwnerJudge
    mod.owner_judgment_policy = owner_judgment_policy
    return mod


def make_fake_hands_core(relay_factory=None):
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
            relay = relay_factory(policy) if relay_factory is not None else cls()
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
        self.latched = []

    def list_tabs(self, session_id):
        self.list_calls.append(session_id)
        return list(self._tabs)

    def latch_stop(self, session_id, reason="owner_stop"):
        self.latched.append((session_id, reason))
        return True

    def stop(self, session_id):
        self.stopped.append(session_id)


def tab_desc(tab_id, key, *, window_id=None, window_known=False):
    return types.SimpleNamespace(
        tab_id=tab_id, conversation_key=key, window_id=window_id,
        window_known=window_known, profile_id=None, origin="https://arena.example",
    )


def make_daemon(*, settings=None, transport="fake", uid=None, relay_settings=None):
    daemon = Daemon.__new__(Daemon)
    cfg = dict(GOOD_SETTINGS if settings is None else settings)
    daemon.config = types.SimpleNamespace(
        judge_section=lambda: dict(cfg),
        relay_section=lambda: dict(relay_settings or {}),
    )
    daemon.provider_router = object()
    daemon._ipc_principal = ContextVar("test_ipc_principal", default=None)
    daemon.relay_transport = FakeTransport() if transport == "fake" else transport
    daemon._relay_sessions = {}
    principal = IpcPrincipal(pid=4242, uid=os.getuid() if uid is None else uid, gid=0)
    daemon._ipc_principal.set(principal)
    return daemon, principal


def pilot_for(targets):
    return {"owner_attested": True, "backend": "browser_mcp", "targets": targets,
            "mapping_ready": True, "background_readonly_passed": True,
            "draft_preservation_passed": True, "supervised_send_passed": True,
            "stop_drill_passed": True, "navigation_drill_passed": True,
            "uncertain_send_drill_passed": True,
            "session_stopped": False, "uncertain_pending": False}


def arm_params(**over):
    params = {
        "session_id": "s1",
        "ttl_seconds": 600,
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


# --------------------------------------------------------------- lifecycle loop


class FakeRelay:
    def __init__(self, policy=None):
        self.policy = types.SimpleNamespace(auto_add_authorized=False)
        self.bindings = ()
        self.active = True
        self.polls = 0
        self.syncs = 0
        self.stopped_with = None
        self.tick_plan = None  # callable(n)->tick dict/obj or raise
        self.sync_plan = None  # callable(n)->summary or raise

    def poll_once(self):
        self.polls += 1
        if self.tick_plan is not None:
            return self.tick_plan(self.polls)
        return types.SimpleNamespace(status="idle", detail="", processed=0)

    def sync_authorized_tabs(self):
        self.syncs += 1
        if self.sync_plan is not None:
            return self.sync_plan(self.syncs)
        return {"added": [], "skipped": []}

    def stop(self, reason="owner_stop"):
        self.stopped_with = reason
        self.active = False


async def wait_until(pred, timeout=5.0):
    import time as _time

    deadline = _time.monotonic() + timeout
    while _time.monotonic() < deadline:
        if pred():
            return True
        await asyncio.sleep(0.005)
    return pred()


def test_loop_polls_status_and_stop():
    relay = FakeRelay()
    judge_mod = make_fake_owner_judge()
    hands_mod = make_fake_hands_core(relay_factory=lambda policy: relay)
    daemon, _p = make_daemon(relay_settings={"poll_interval_seconds": 0.01})

    async def main():
        with StubModules(judge_mod, hands_mod):
            out = await daemon._relay_arm(arm_params())
            assert out["ok"] is True, out
            assert await wait_until(lambda: relay.polls >= 3)
            status = await daemon._relay_status({"session_id": "s1"})
            assert status["ok"] is True
            (entry,) = status["sessions"]
            assert entry["state"] == "running" and entry["loop_running"] is True
            assert entry["last_tick"]["status"] == "idle"
            assert entry["poll_interval_seconds"] == 0.01
            stopped = await daemon._relay_stop({"session_id": "s1"})
            assert stopped["ok"] is True
            count = relay.polls
            await asyncio.sleep(0.06)
            assert relay.polls == count  # loop really ended
            status2 = await daemon._relay_status({})
            assert status2["sessions"] == []

    asyncio.run(main())
    assert relay.stopped_with == "owner_stop"
    assert daemon.relay_transport.stopped == ["s1"]


def test_loop_paused_tick_ends_loop_without_retry():
    relay = FakeRelay()

    def plan(n):
        if n >= 3:
            return types.SimpleNamespace(status="paused", detail="send_not_confirmed", processed=1)
        return types.SimpleNamespace(status="idle", detail="", processed=0)

    relay.tick_plan = plan
    daemon, _p = make_daemon(relay_settings={"poll_interval_seconds": 0.01})

    async def main():
        with StubModules(make_fake_owner_judge(),
                         make_fake_hands_core(relay_factory=lambda policy: relay)):
            assert (await daemon._relay_arm(arm_params()))["ok"] is True
            assert await wait_until(
                lambda: daemon._relay_sessions["s1"]["state"] == "paused")
            await asyncio.sleep(0.05)
            assert relay.polls == 3  # terminal: no further polls/retries
            status = await daemon._relay_status({"session_id": "s1"})
            (entry,) = status["sessions"]
            assert entry["state"] == "paused"
            assert entry["last_tick"]["detail"] == "send_not_confirmed"
            assert entry["loop_running"] is False

    asyncio.run(main())


def test_loop_poll_exception_recorded_failed():
    relay = FakeRelay()

    def plan(n):
        raise RuntimeError("coordinator exploded")

    relay.tick_plan = plan
    daemon, _p = make_daemon(relay_settings={"poll_interval_seconds": 0.01})

    async def main():
        with StubModules(make_fake_owner_judge(),
                         make_fake_hands_core(relay_factory=lambda policy: relay)):
            assert (await daemon._relay_arm(arm_params()))["ok"] is True
            assert await wait_until(
                lambda: daemon._relay_sessions["s1"]["state"] == "failed")
            entry = daemon._relay_sessions["s1"]
            assert "RuntimeError" in entry["error"]

    asyncio.run(main())


def test_loop_sync_only_when_authorized_and_errors_recorded():
    relay = FakeRelay()
    relay.policy = types.SimpleNamespace(auto_add_authorized=True)
    relay.sync_plan = lambda n: (_ for _ in ()).throw(RuntimeError("discovery boom"))
    daemon, _p = make_daemon(relay_settings={"poll_interval_seconds": 0.01})

    async def main():
        with StubModules(make_fake_owner_judge(),
                         make_fake_hands_core(relay_factory=lambda policy: relay)):
            assert (await daemon._relay_arm(arm_params(auto_add_authorized=True)))["ok"] is True
            assert await wait_until(lambda: relay.syncs >= 2)
            entry = daemon._relay_sessions["s1"]
            assert "discovery boom" in entry["last_sync_error"]
            assert entry["state"] == "running"  # transient sync failure: polling continues
            relay.active = False  # coordinator stopped itself (fail-closed inside)
            assert await wait_until(lambda: entry["state"] == "stopped")

    asyncio.run(main())


def test_arm_forwards_auto_route_limits():
    judge_mod = make_fake_owner_judge()
    daemon, _p = make_daemon()
    with StubModules(judge_mod, make_fake_hands_core()):
        out = run_arm(daemon, arm_params(
            auto_add_authorized=True, auto_route_to="conv-b",
            auto_route_from="conv-a", authorized_profile_id="prof-1"))
    assert out["ok"] is True, out
    limits = judge_mod.calls[0]["limits"]
    assert limits["auto_route_to"] == "conv-b"
    assert limits["auto_route_from"] == "conv-a"
    assert limits["auto_add_authorized"] is True
    assert limits["authorized_profile_id"] == "prof-1"


def test_arm_invalid_poll_interval_refused():
    daemon, _p = make_daemon(relay_settings={"poll_interval_seconds": 0})
    with StubModules(make_fake_owner_judge(), make_fake_hands_core()):
        out = run_arm(daemon, arm_params())
    assert out["ok"] is False and "poll_interval_seconds" in out["error"]


# --------------------------------------------------------------- transport construction


class _StubModuleCtx:
    def __init__(self, modules):
        self.modules = modules
        self.saved = {}

    def __enter__(self):
        for name, mod in self.modules.items():
            self.saved[name] = sys.modules.get(name)
            sys.modules[name] = mod
        return self

    def __exit__(self, *exc):
        for name, old in self.saved.items():
            if old is None:
                sys.modules.pop(name, None)
            else:
                sys.modules[name] = old
        return False


def _browser_link_stubs(*, explode=False):
    calls = {"argv": None, "clients": 0, "hosts": 0, "transports": 0, "connects": 0}

    class SubprocessLineTransport:
        def __init__(self, argv, **kw):
            if explode:
                raise OSError("spawn failed")
            calls["argv"] = argv

    class McpClient:
        def __init__(self, transport, **kw):
            calls["clients"] += 1
            self.transport = transport

    class BrowserMcpHost:
        def __init__(self, client):
            calls["hosts"] += 1
            self.client = client

    class ScopedTabTransport:
        def __init__(self, host, **kwargs):
            calls["transports"] += 1
            calls["storage"] = kwargs.get("storage")
            self.host = host

    class DaemonChannel:
        def __init__(self, path):
            calls["path"] = path

        def connect(self):
            calls["connects"] += 1

    mods = {}
    for name, attrs in (
        ("assistant.browser_link.mcp_client",
         {"McpClient": McpClient, "SubprocessLineTransport": SubprocessLineTransport}),
        ("assistant.browser_link.browser_mcp_host", {"BrowserMcpHost": BrowserMcpHost}),
        ("assistant.browser_link.transport", {"ScopedTabTransport": ScopedTabTransport}),
        ("assistant.browser_link.native_host", {"DaemonChannel": DaemonChannel}),
    ):
        mod = types.ModuleType(name)
        for key, val in attrs.items():
            setattr(mod, key, val)
        mods[name] = mod
    return calls, mods


def test_transport_construction_browser_mcp_cached(tmp_path):
    calls, mods = _browser_link_stubs()
    daemon, _p = make_daemon(transport=None, relay_settings={
        "transport": "browser_mcp", "browser_mcp_server": "node server.js --flag"})
    daemon.config.state_dir = tmp_path
    with _StubModuleCtx(mods):
        t1 = daemon._get_relay_transport()
        t2 = daemon._get_relay_transport()
    assert t1 is t2 and calls["transports"] == 1 and calls["clients"] == 1
    assert calls["argv"] == ["node", "server.js", "--flag"]


def test_transport_construction_extension_connects(tmp_path):
    calls, mods = _browser_link_stubs()
    daemon, _p = make_daemon(transport=None, relay_settings={
        "transport": "extension", "extension_socket": "/tmp/elaria-link.sock"})
    daemon.config.state_dir = tmp_path
    with _StubModuleCtx(mods):
        daemon._get_relay_transport()
    assert calls["path"] == "/tmp/elaria-link.sock" and calls["connects"] == 1


def test_transport_construction_refusals():
    calls, mods = _browser_link_stubs()
    unconfigured, _p = make_daemon(transport=None, relay_settings={})
    with _StubModuleCtx(mods), pytest.raises(PermissionError) as exc:
        unconfigured._get_relay_transport()
    assert "(judge_unavailable)" in str(exc.value)

    missing_cmd, _p2 = make_daemon(transport=None, relay_settings={
        "transport": "browser_mcp", "browser_mcp_server": "  "})
    with _StubModuleCtx(mods), pytest.raises(PermissionError) as exc2:
        missing_cmd._get_relay_transport()
    assert "browser_mcp_server" in str(exc2.value)

    calls2, mods2 = _browser_link_stubs(explode=True)
    exploding, _p3 = make_daemon(transport=None, relay_settings={
        "transport": "browser_mcp", "browser_mcp_server": "secret-cmd --token abc"})
    with _StubModuleCtx(mods2), pytest.raises(PermissionError) as exc3:
        exploding._get_relay_transport()
    text = str(exc3.value)
    assert "(judge_unavailable)" in text and "secret-cmd" not in text and "abc" not in text


def test_injected_transport_wins_over_config():
    calls, mods = _browser_link_stubs()
    injected = FakeTransport()
    daemon, _p = make_daemon(transport=injected, relay_settings={
        "transport": "browser_mcp", "browser_mcp_server": "node x.js"})
    with _StubModuleCtx(mods):
        assert daemon._get_relay_transport() is injected
    assert calls["transports"] == 0


# --------------------------------------------------------------- real coordinator integration


def test_real_coordinator_transport_integration():
    import inspect as _inspect

    try:
        from assistant.hands.core import OwnerScopedRelay, RelayPolicy
        capable = ("routes" in _inspect.signature(OwnerScopedRelay.start).parameters
                   and hasattr(OwnerScopedRelay, "sync_authorized_tabs")
                   and hasattr(OwnerScopedRelay, "poll_once"))
    except Exception:
        capable = False
    if not capable:
        pytest.skip("real coordinator API not present in this tree")

    from assistant.browser_link import BrowserMcpHost, ScopedTabTransport
    from test_z_browser_mcp import ARENA, FakeBrowserMcpServer, FakeMcpPage

    # Only the judge-policy function is stubbed (returns a REAL RelayPolicy);
    # coordinator + transport + host are the real production objects.
    judge_mod = make_fake_owner_judge()

    def real_policy(judge, instructions, principal, routes, *, allow_new_routes=False, allow_multipart=False, **limits):
        judge_mod.calls.append({
            "routes": routes, "limits": limits,
            "allow_multipart": allow_multipart})
        kw = {"ttl_seconds": 600, "default_action": "relay"}
        kw.update(limits)
        return RelayPolicy(**kw)

    judge_mod.owner_judgment_policy = real_policy

    def build_world():
        # NOTE: no pre-designation — the real coordinator's start()
        # requires an UNBOUND transport session and designates each
        # target itself.
        server = FakeBrowserMcpServer()
        transport = ScopedTabTransport(BrowserMcpHost(server))
        page_a = FakeMcpPage(path="/chat/conv-a", conversation_key="conv-a")
        page_b = FakeMcpPage(path="/chat/conv-b", conversation_key="conv-b")
        tab_a = server.add_tab(page_a)
        tab_b = server.add_tab(page_b)
        return server, transport, page_a, page_b, tab_a, tab_b

    def params_for(tab_a, tab_b):
        targets = [
            {"tab_id": tab_a, "origin": ARENA, "conversation_key": "conv-a"},
            {"tab_id": tab_b, "origin": ARENA, "conversation_key": "conv-b"},
        ]
        pilot = {"owner_attested": True, "backend": "browser_mcp", "targets": targets,
                 "mapping_ready": True, "background_readonly_passed": True,
                 "draft_preservation_passed": True, "supervised_send_passed": True,
                 "stop_drill_passed": True, "navigation_drill_passed": True,
                 "uncertain_send_drill_passed": True,
                 "session_stopped": False, "uncertain_pending": False}
        return arm_params(ttl_seconds=600, targets=targets, pilot_evidence=pilot)

    server, transport, page_a, page_b, tab_a, tab_b = build_world()
    daemon, _p = make_daemon(
        transport=transport, relay_settings={"poll_interval_seconds": 0.01})
    params = params_for(tab_a, tab_b)

    async def main():
        with StubModules(judge_mod, sys.modules.get("assistant.hands.core")):
            out = await daemon._relay_arm(params)
            assert out["ok"] is True, out
            page_a.seed("assistant", "exact relayed text 🚀\nsecond line")
            assert await wait_until(
                lambda: any(r["text"] == "exact relayed text 🚀\nsecond line"
                            for r in page_b.rows), timeout=8.0)
            assert page_b.clicks == 1
            await asyncio.sleep(0.15)
            assert page_b.clicks == 1  # own echo never bounces back
            status = await daemon._relay_status({"session_id": "s1"})
            (entry,) = status["sessions"]
            assert entry["state"] == "running"
            assert entry["last_tick"]["status"] in ("processed", "idle")
            stopped = await daemon._relay_stop({"session_id": "s1"})
            assert stopped["ok"] is True

    asyncio.run(main())

    # Uncertain send: ack lost after the click -> paused, exactly one click.
    server2, transport2, page_a2, page_b2, tab_a2, tab_b2 = build_world()
    server2.drop_click = "lose"
    daemon2, _p2 = make_daemon(
        transport=transport2, relay_settings={"poll_interval_seconds": 0.01})

    async def main2():
        with StubModules(judge_mod, sys.modules.get("assistant.hands.core")):
            assert (await daemon2._relay_arm(params_for(tab_a2, tab_b2)))["ok"] is True
            page_a2.seed("assistant", "uncertain text")
            assert await wait_until(
                lambda: daemon2._relay_sessions["s1"]["state"] == "paused",
                timeout=8.0)
            await asyncio.sleep(0.1)
            assert page_b2.clicks == 1  # never auto-retried

    asyncio.run(main2())


# --------------------------------------------------------------- lifecycle blockers (manager round)


def test_loop_waiting_tick_is_nonterminal():
    seq = [
        types.SimpleNamespace(status="waiting", detail="source_streaming", processed=0),
        types.SimpleNamespace(status="waiting", detail="source_streaming", processed=0),
        types.SimpleNamespace(status="processed", detail="", processed=1),
        types.SimpleNamespace(status="idle", detail="", processed=0),
    ]
    relay = FakeRelay()
    relay.tick_plan = lambda n: seq[min(n - 1, len(seq) - 1)]
    daemon, _p = make_daemon(relay_settings={"poll_interval_seconds": 0.01})

    async def main():
        with StubModules(make_fake_owner_judge(),
                         make_fake_hands_core(relay_factory=lambda policy: relay)):
            assert (await daemon._relay_arm(arm_params()))["ok"] is True
            assert await wait_until(lambda: relay.polls >= 4)
            entry = daemon._relay_sessions["s1"]
            assert entry["state"] == "running"  # waiting did not kill the loop
            assert (await daemon._relay_stop({"session_id": "s1"}))["ok"] is True

    asyncio.run(main())


def _blocking_relay(release):
    relay = FakeRelay()

    def plan(n):
        release.wait(10)
        return types.SimpleNamespace(status="processed", detail="", processed=1)

    relay.tick_plan = plan
    return relay


def test_stop_during_blocked_poll_latches_before_drain():
    import threading

    release = threading.Event()
    relay = _blocking_relay(release)
    daemon, _p = make_daemon(relay_settings={"poll_interval_seconds": 0.01})

    async def main():
        with StubModules(make_fake_owner_judge(),
                         make_fake_hands_core(relay_factory=lambda policy: relay)):
            assert (await daemon._relay_arm(arm_params()))["ok"] is True
            assert await wait_until(lambda: relay.polls >= 1)
            entry = daemon._relay_sessions["s1"]
            stop_task = asyncio.create_task(
                daemon._relay_stop({"session_id": "s1"}))
            await asyncio.sleep(0.15)
            # Latches engage BEFORE the blocked worker is released:
            assert relay.active is False
            assert daemon.relay_transport.stopped == ["s1"]
            assert entry["state"] in ("stopping", "stopped")
            release.set()
            out = await asyncio.wait_for(stop_task, timeout=5)
            assert out["ok"] is True
            await asyncio.sleep(0.05)
            assert relay.polls == 1  # no further polls after latch
            assert entry["state"] == "stopped"
            assert entry["last_tick"] is None  # in-flight tick discarded, not success

    asyncio.run(main())


def test_shutdown_latches_sessions_and_closes_transport():
    import threading

    release = threading.Event()
    relay = _blocking_relay(release)
    daemon, _p = make_daemon(relay_settings={"poll_interval_seconds": 0.01})
    closed = []
    daemon.relay_transport._host = types.SimpleNamespace(
        close=lambda: closed.append(1))

    async def main():
        with StubModules(make_fake_owner_judge(),
                         make_fake_hands_core(relay_factory=lambda policy: relay)):
            assert (await daemon._relay_arm(arm_params()))["ok"] is True
            assert await wait_until(lambda: relay.polls >= 1)
            entry = daemon._relay_sessions["s1"]
            await daemon._shutdown_relay_sessions(drain_timeout=0.2)
            assert relay.active is False
            assert daemon.relay_transport.stopped == ["s1"]
            assert closed == [1]
            assert entry["state"] == "stopped"
            release.set()
            await asyncio.sleep(0.05)
            assert relay.polls == 1
            assert entry["last_tick"] is None

    asyncio.run(main())


def _real_world():
    """Real coordinator/transport world; skips when the tree lacks the
    real coordinator API. Only the judge-policy factory is stubbed
    (returning a real RelayPolicy)."""
    import inspect as _inspect

    try:
        from assistant.hands.core import OwnerScopedRelay, RelayPolicy
        capable = ("routes" in _inspect.signature(OwnerScopedRelay.start).parameters
                   and hasattr(OwnerScopedRelay, "sync_authorized_tabs")
                   and hasattr(OwnerScopedRelay, "poll_once"))
    except Exception:
        capable = False
    if not capable:
        pytest.skip("real coordinator API not present in this tree")

    from assistant.browser_link import BrowserMcpHost, ScopedTabTransport
    from test_z_browser_mcp import ARENA, FakeBrowserMcpServer, FakeMcpPage

    judge_mod = make_fake_owner_judge()

    def real_policy(judge, instructions, principal, routes, *, allow_new_routes=False, allow_multipart=False, **limits):
        kw = {"ttl_seconds": 600, "default_action": "relay"}
        kw.update(limits)
        return RelayPolicy(**kw)

    judge_mod.owner_judgment_policy = real_policy
    server = FakeBrowserMcpServer()
    transport = ScopedTabTransport(BrowserMcpHost(server))
    page_a = FakeMcpPage(path="/chat/conv-a", conversation_key="conv-a")
    page_b = FakeMcpPage(path="/chat/conv-b", conversation_key="conv-b")
    tab_a = server.add_tab(page_a)
    tab_b = server.add_tab(page_b)
    targets = [
        {"tab_id": tab_a, "origin": ARENA, "conversation_key": "conv-a"},
        {"tab_id": tab_b, "origin": ARENA, "conversation_key": "conv-b"},
    ]
    params = arm_params(ttl_seconds=600, targets=targets, pilot_evidence=pilot_for(targets))
    return server, transport, page_a, page_b, judge_mod, params


def test_real_streaming_waiting_then_complete_independent_routes():
    server, transport, page_a, page_b, judge_mod, params = _real_world()
    daemon, _p = make_daemon(
        transport=transport, relay_settings={"poll_interval_seconds": 0.01})

    async def main():
        with StubModules(judge_mod, sys.modules.get("assistant.hands.core")):
            assert (await daemon._relay_arm(params))["ok"] is True
            page_a.seed("assistant", "streaming body", complete_state="streaming")
            page_b.seed("assistant", "independent from b")
            # B -> A proceeds while A is still streaming (independent routes);
            # A -> B dispatches nothing while its source is incomplete.
            assert await wait_until(
                lambda: any(r["text"] == "independent from b" for r in page_a.rows),
                timeout=8.0)
            assert page_b.clicks == 0
            entry = daemon._relay_sessions["s1"]
            assert await wait_until(
                lambda: (entry.get("last_tick") or {}).get("status") == "waiting",
                timeout=8.0)
            assert entry["state"] == "running"
            for row in page_a.rows:
                if row["text"] == "streaming body":
                    row["complete_state"] = "complete"
            assert await wait_until(
                lambda: any(r["text"] == "streaming body" for r in page_b.rows),
                timeout=8.0)
            await asyncio.sleep(0.15)
            sent = [r for r in page_b.rows if r["text"] == "streaming body"]
            assert len(sent) == 1 and page_b.clicks == 1  # exactly one send
            assert (await daemon._relay_stop({"session_id": "s1"}))["ok"] is True

    asyncio.run(main())


def test_real_stop_during_click_in_flight_is_not_success():
    import threading

    server, transport, page_a, page_b, judge_mod, params = _real_world()
    entered = threading.Event()
    gate = threading.Event()
    orig_deliver = page_b.deliver_click

    def gated_deliver():
        entered.set()
        gate.wait(10)
        orig_deliver()

    page_b.deliver_click = gated_deliver
    daemon, _p = make_daemon(
        transport=transport, relay_settings={"poll_interval_seconds": 0.01})

    async def main():
        with StubModules(judge_mod, sys.modules.get("assistant.hands.core")):
            assert (await daemon._relay_arm(params))["ok"] is True
            entry = daemon._relay_sessions["s1"]
            relay = entry["relay"]
            page_a.seed("assistant", "in flight text")
            assert await wait_until(lambda: entered.is_set(), timeout=8.0)
            stop_task = asyncio.create_task(
                daemon._relay_stop({"session_id": "s1"}))
            await asyncio.sleep(0.2)
            # Latched while the click is still blocked in the worker:
            assert relay.active is False
            assert transport.status("s1")["state"] == "STOPPED"
            gate.set()
            out = await asyncio.wait_for(stop_task, timeout=8.0)
            assert out["ok"] is True
            await asyncio.sleep(0.2)
            assert page_b.clicks == 1  # the in-flight click landed once...
            assert entry["state"] == "stopped"
            last = entry.get("last_tick")
            # ...but was never recorded as a successful delivery.
            assert last is None or last.get("status") != "processed"

    asyncio.run(main())


# ------------------------------------------- multipart arm + deferred/stop (manager round)


def test_arm_forwards_allow_multipart_and_validates_bool():
    judge_mod = make_fake_owner_judge()
    hands_mod = make_fake_hands_core()
    daemon, _p = make_daemon()
    with StubModules(judge_mod, hands_mod):
        out = run_arm(daemon, arm_params(allow_multipart=True))
    assert out["ok"] is True, out
    assert judge_mod.calls[0]["allow_multipart"] is True
    assert "allow_multipart" not in judge_mod.calls[0]["limits"]
    status = asyncio.run(daemon._relay_status({"session_id": "s1"}))
    assert status["sessions"][0]["allow_multipart"] is True
    asyncio.run(daemon._relay_stop({"session_id": "s1"}))

    daemon2, _p2 = make_daemon()
    judge_mod2 = make_fake_owner_judge()
    with StubModules(judge_mod2, make_fake_hands_core()):
        bad = run_arm(daemon2, arm_params(allow_multipart=1))
    assert bad["ok"] is False and "allow_multipart must be a boolean" in bad["error"]
    assert judge_mod2.calls == []


def test_arm_multipart_unsupported_by_judge_refuses_honestly():
    judge_mod = make_fake_owner_judge()

    def legacy_policy(judge, instructions, principal, routes, *,
                      allow_new_routes=False, **limits):
        judge_mod.calls.append({"limits": limits})
        return types.SimpleNamespace(kind="legacy")

    judge_mod.owner_judgment_policy = legacy_policy
    daemon, _p = make_daemon()
    with StubModules(judge_mod, make_fake_hands_core()):
        refused = run_arm(daemon, arm_params(allow_multipart=True))
        assert refused["ok"] is False and "multipart" in refused["error"] \
            and "(judge_unavailable)" in refused["error"]
        assert judge_mod.calls == []  # refused before the policy call
        ok = run_arm(daemon, arm_params())  # default off: legacy path works
    assert ok["ok"] is True
    asyncio.run(daemon._relay_stop({"session_id": "s1"}))


def test_loop_judge_deferred_resumable_is_nonterminal():
    seq = [
        types.SimpleNamespace(status="paused", detail="judge_deferred", processed=0),
        types.SimpleNamespace(status="waiting", detail="judge_deferred", processed=0),
        types.SimpleNamespace(status="processed", detail="", processed=1),
        types.SimpleNamespace(status="idle", detail="", processed=0),
    ]
    relay = FakeRelay()
    relay.tick_plan = lambda n: seq[min(n - 1, len(seq) - 1)]  # active stays True
    daemon, _p = make_daemon(relay_settings={"poll_interval_seconds": 0.01})

    async def main():
        with StubModules(make_fake_owner_judge(),
                         make_fake_hands_core(relay_factory=lambda policy: relay)):
            assert (await daemon._relay_arm(
                arm_params(allow_multipart=True)))["ok"] is True
            assert await wait_until(lambda: relay.polls >= 4)
            entry = daemon._relay_sessions["s1"]
            assert entry["state"] == "running"  # deferral did not kill the loop
            assert entry["last_deferred"]["resumable"] is True
            assert (await daemon._relay_stop({"session_id": "s1"}))["ok"] is True

    asyncio.run(main())


def test_loop_judge_deferred_stopped_coordinator_fails_closed():
    relay = FakeRelay()

    def plan(n):
        relay.active = False  # coordinator stopped/advanced (current O shape)
        return types.SimpleNamespace(status="paused", detail="judge_deferred", processed=0)

    relay.tick_plan = plan
    daemon, _p = make_daemon(relay_settings={"poll_interval_seconds": 0.01})

    async def main():
        with StubModules(make_fake_owner_judge(),
                         make_fake_hands_core(relay_factory=lambda policy: relay)):
            assert (await daemon._relay_arm(
                arm_params(allow_multipart=True)))["ok"] is True
            assert await wait_until(
                lambda: daemon._relay_sessions["s1"]["state"] == "paused")
            entry = daemon._relay_sessions["s1"]
            assert entry["last_deferred"]["resumable"] is False
            polls = relay.polls
            await asyncio.sleep(0.05)
            assert relay.polls == polls  # no blind re-poll after fail-closed

    asyncio.run(main())


def test_stop_latches_immediately_and_stops_off_loop():
    import threading

    class BlockingStopRelay(FakeRelay):
        def __init__(self):
            super().__init__()
            self.entered = threading.Event()
            self.release = threading.Event()

        def stop(self, reason="owner_stop"):
            self.entered.set()
            self.release.wait(5)
            super().stop(reason)

    relay = BlockingStopRelay()
    daemon, _p = make_daemon(relay_settings={"poll_interval_seconds": 0.01})

    async def main():
        with StubModules(make_fake_owner_judge(),
                         make_fake_hands_core(relay_factory=lambda policy: relay)):
            assert (await daemon._relay_arm(arm_params()))["ok"] is True
            assert await wait_until(lambda: relay.polls >= 1)
            entry = daemon._relay_sessions["s1"]
            stop_task = asyncio.create_task(
                daemon._relay_stop({"session_id": "s1"}))
            await asyncio.sleep(0.15)
            # Immediate nonblocking local latch, while the blocking
            # coordinator stop runs in a worker thread:
            assert daemon.relay_transport.latched == [("s1", "owner_stop")]
            assert relay.entered.is_set()
            assert entry["state"] == "stopping"
            assert relay.active is True  # worker still inside stop()
            relay.release.set()
            out = await asyncio.wait_for(stop_task, timeout=5)
            assert out["ok"] is True
            assert relay.active is False
            assert daemon.relay_transport.stopped == ["s1"]

    asyncio.run(main())


def test_relay_status_surfaces_route_and_delivery_evidence():
    relay = FakeRelay()
    relay.status = lambda: {
        "state": "ARMED", "reason": "armed", "deferred_judgments": 1,
        "judgment_routes": [{"source": "a", "destination": "b", "state": "refused"}],
        "message_text": "must not be exposed",
    }
    daemon, _p = make_daemon()
    daemon.relay_transport.status = lambda sid: {
        "session_id": sid,
        "attempts": {"confirmed": 2, "refused": 1, "uncertain": 1, "dispatched": 0},
    }

    async def main():
        with StubModules(make_fake_owner_judge(),
                         make_fake_hands_core(relay_factory=lambda policy: relay)):
            assert (await daemon._relay_arm(arm_params()))["ok"]
            result = await daemon._relay_status({"session_id": "s1"})
            entry = result["sessions"][0]
            assert entry["coordinator"]["judgment_routes"][0]["state"] == "refused"
            assert entry["coordinator"]["deferred_judgments"] == 1
            assert entry["delivery_attempts"] == {
                "confirmed": 2, "refused": 1, "uncertain": 1, "dispatched": 0}
            assert "must not be exposed" not in str(result)
            await daemon._relay_stop({"session_id": "s1"})

    asyncio.run(main())


def test_configured_daemon_uses_durable_relay_storage(tmp_path):
    calls, mods = _browser_link_stubs()
    daemon, _p = make_daemon(transport=None, relay_settings={
        "transport": "browser_mcp", "browser_mcp_server": "node server.js"})
    daemon.config.state_dir = tmp_path / "private-state"
    with _StubModuleCtx(mods):
        daemon._get_relay_transport()
    assert isinstance(calls["storage"], SQLiteSessionStorage)
    calls["storage"].set("probe", {"saved": True})
    reopened = SQLiteSessionStorage(daemon.config.state_dir / "browser-relay.sqlite3")
    assert reopened.get("probe") == {"saved": True}


def test_constructed_relay_without_durable_storage_fails_closed():
    _calls, mods = _browser_link_stubs()
    daemon, _p = make_daemon(transport=None, relay_settings={
        "transport": "browser_mcp", "browser_mcp_server": "node server.js"})
    with _StubModuleCtx(mods), pytest.raises(PermissionError, match="durable storage"):
        daemon._get_relay_transport()


def test_recovery_ipc_is_owner_only_and_never_connects_browser(tmp_path):
    from assistant.browser_link import BrowserMcpHost, ScopedTabTransport
    from test_z_browser_mcp import FakeBrowserMcpServer, FakeClock, FakeMcpPage, designate

    state_dir = tmp_path / "state"
    storage = SQLiteSessionStorage(state_dir / "browser-relay.sqlite3")
    server = FakeBrowserMcpServer()
    page = FakeMcpPage()
    transport = ScopedTabTransport(BrowserMcpHost(server), clock=FakeClock(), storage=storage)
    binding = designate(transport, server.add_tab(page))
    transport.send(binding, "private content", attempt_id="delivered")
    daemon, _ = make_daemon(transport=None)
    daemon.config.state_dir = state_dir

    async def exercise():
        result = await daemon.handle("relay.recovery", {"session_id": "s1"})
        assert result["ok"] and result["batches"][0]["state"] == "confirmed"
        assert "private content" not in str(result)
        assert daemon.relay_transport is None
        assert not (await daemon.handle("relay.freeze", {"session_id": "s1"}))["ok"]
        frozen = await daemon.handle("relay.freeze", {"session_id": "s1", "confirm": True})
        assert frozen["ok"] and frozen["browser_stop_not_guaranteed"]
        assert frozen["automatic_retry_safe"] is False
        assert SQLiteSessionStorage(state_dir / "browser-relay.sqlite3").get("state")["stopped"]["s1"] == "owner_recovery"
        assert page.clicks == 1
        daemon._ipc_principal.set(None)
        with pytest.raises(PermissionError):
            await daemon.handle("relay.recovery", {})
        with pytest.raises(PermissionError):
            await daemon.handle("relay.freeze", {"session_id": "s1", "confirm": True})

    asyncio.run(exercise())


def test_recovery_freeze_refuses_live_session_and_missing_store(tmp_path):
    daemon, _ = make_daemon(transport=None)
    daemon.config.state_dir = tmp_path / "state"

    async def exercise():
        missing = await daemon._relay_recovery({})
        assert missing["ok"] is False and not daemon.config.state_dir.exists()
        daemon._relay_sessions["s1"] = {"state": "running"}
        result = await daemon._relay_freeze({"session_id": "s1", "confirm": True})
        assert result == {"ok": False, "error": "stop the active relay first"}

    asyncio.run(exercise())


def test_owner_recovery_review_requires_freeze_and_confirmation(tmp_path):
    from assistant.browser_link import BrowserMcpHost, ScopedTabTransport
    from test_z_browser_mcp import FakeBrowserMcpServer, FakeClock, FakeMcpPage, designate

    state_dir = tmp_path / "state"
    server = FakeBrowserMcpServer()
    a = FakeMcpPage()
    b = FakeMcpPage(path="/chat/conv-2", conversation_key="conv-2")
    t = ScopedTabTransport(BrowserMcpHost(server), clock=FakeClock(),
                           storage=SQLiteSessionStorage(state_dir / "browser-relay.sqlite3"))
    source = designate(t, server.add_tab(a))
    target = designate(t, server.add_tab(b), key="conv-2")
    t.reserve_fanout("s1", source.binding_id, 1, "a" * 64, "b" * 64,
                     ((target.binding_id, "attempt-1"),))
    daemon, _ = make_daemon(transport=None)
    daemon.config.state_dir = state_dir

    async def exercise():
        review = {"session_id": "s1", "fanout_id": "attempt-1", "confirm": True}
        assert not (await daemon.handle("relay.review", review))["ok"]
        assert not (await daemon.handle("relay.review", {**review, "confirm": False}))["ok"]
        assert (await daemon.handle("relay.freeze", {"session_id": "s1", "confirm": True}))["ok"]
        result = await daemon.handle("relay.review", review)
        assert result["ok"] and result["owner_reviewed"] is True
        assert result["delivery_proven"] is False and result["automatic_retry_safe"] is False
        inventory = await daemon.handle("relay.recovery", {"session_id": "s1"})
        [record] = inventory["fanouts"]
        assert record["owner_reviewed"] is True
        assert record["destinations"][0]["state"] == "not_recorded"
        archive = {"session_id": "s1", "fanout_id": "attempt-1", "confirm": True}
        assert not (await daemon.handle("relay.archive", {**archive, "confirm": False}))["ok"]
        archived = await daemon.handle("relay.archive", archive)
        assert archived["ok"] and archived["delivery_proven_by_archive"] is False
        old = await daemon.handle("relay.recovery", {"session_id": "s1", "archived": True})
        assert old["fanouts"][0]["fanout_id"] == "attempt-1"
        assert old["fanouts"][0]["owner_reviewed"] is True
        assert a.clicks == b.clicks == 0
        daemon._ipc_principal.set(None)
        with pytest.raises(PermissionError):
            await daemon.handle("relay.review", review)
        with pytest.raises(PermissionError):
            await daemon.handle("relay.archive", archive)

    asyncio.run(exercise())


def test_recovery_freeze_can_review_released_bindings(tmp_path):
    from assistant.browser_link import BrowserMcpHost, ScopedTabTransport
    from test_z_browser_mcp import FakeBrowserMcpServer, FakeClock, FakeMcpPage, designate

    state_dir = tmp_path / "state"
    server = FakeBrowserMcpServer()
    a = FakeMcpPage()
    b = FakeMcpPage(path="/chat/conv-2", conversation_key="conv-2")
    t = ScopedTabTransport(BrowserMcpHost(server), clock=FakeClock(),
                           storage=SQLiteSessionStorage(state_dir / "browser-relay.sqlite3"))
    source = designate(t, server.add_tab(a))
    target = designate(t, server.add_tab(b), key="conv-2")
    t.reserve_fanout("s1", source.binding_id, 1, "a" * 64, "b" * 64,
                     ((target.binding_id, "attempt-1"),))
    t.release_binding(source)
    t.release_binding(target)
    daemon, _ = make_daemon(transport=None)
    daemon.config.state_dir = state_dir

    async def exercise():
        assert (await daemon.handle("relay.freeze", {"session_id": "s1", "confirm": True}))["ok"]
        assert (await daemon.handle("relay.review", {
            "session_id": "s1", "fanout_id": "attempt-1", "confirm": True}))["ok"]
        assert not (await daemon.handle("relay.freeze", {
            "session_id": "typo", "confirm": True}))["ok"]

    asyncio.run(exercise())


def test_autonomous_real_browser_arming_requires_scoped_pilot_attestation():
    import copy

    server, transport, a, b, judge_mod, params = _real_world()
    daemon, _ = make_daemon(transport=transport)
    invalid = []
    missing = copy.deepcopy(params)
    missing.pop("pilot_evidence")
    invalid.append(missing)
    for key, value in (("mapping_ready", False), ("supervised_send_passed", "true"),
                       ("uncertain_pending", True), ("owner_attested", 1),
                       ("backend", "extension")):
        case = copy.deepcopy(params)
        case["pilot_evidence"][key] = value
        invalid.append(case)
    case = copy.deepcopy(params)
    case["pilot_evidence"]["targets"] = copy.deepcopy(params["targets"])
    case["pilot_evidence"]["targets"][0]["conversation_key"] = "different"
    invalid.append(case)
    case = copy.deepcopy(params)
    case["pilot_evidence"]["targets"] = copy.deepcopy(params["targets"])
    case["pilot_evidence"]["targets"][0]["tab_id"] = True
    invalid.append(case)
    case = copy.deepcopy(params)
    case["auto_add_authorized"] = True
    invalid.append(case)

    async def exercise():
        with StubModules(judge_mod, sys.modules.get("assistant.hands.core")):
            for case in invalid:
                result = await daemon._relay_arm(case)
                assert result["ok"] is False and "pilot_required" in result["error"]
                assert transport.status("s1")["state"] == "UNBOUND"
                assert a.clicks == b.clicks == 0
            assert (await daemon._relay_arm(params))["ok"] is True
            await daemon._relay_stop({"session_id": "s1"})

    asyncio.run(exercise())


def test_autonomous_arming_refuses_unknown_real_browser_host():
    from assistant.browser_link import ScopedTabTransport

    daemon, _ = make_daemon(transport=ScopedTabTransport(object()))
    result = asyncio.run(daemon._relay_arm(arm_params()))
    assert result["ok"] is False and "unverified browser transport" in result["error"]


def test_relay_discovery_is_owner_only_candidate_metadata_without_binding():
    from assistant.browser_link import BrowserMcpHost, ScopedTabTransport
    from test_z_browser_mcp import FakeBrowserMcpServer, FakeClock, FakeMcpPage

    server = FakeBrowserMcpServer()
    page = FakeMcpPage(path="/chat/conv-a", conversation_key="conv-a",
                       title="private title must not appear")
    tab_id = server.add_tab(page)
    t = ScopedTabTransport(BrowserMcpHost(server), clock=FakeClock())
    daemon, _ = make_daemon(transport=t)

    async def exercise():
        out = await daemon.handle("relay.discover", {"session_id": "s1"})
        assert out["ok"] and out["candidate_only"] and out["identity_may_be_stale"]
        assert out["tabs"] == [{"tab_id": tab_id, "origin": page.origin,
                                "conversation_key": "conv-a", "window_known": False,
                                "window_id": None}]
        assert "private title must not appear" not in str(out)
        assert t.status("s1")["state"] == "UNBOUND" and page.clicks == 0
        assert not (await daemon.handle("relay.discover", {
            "session_id": "s1", "limit": True}))["ok"]
        t.stop("s1", "owner_stop")
        assert not (await daemon.handle("relay.discover", {"session_id": "s1"}))["ok"]
        daemon._ipc_principal.set(None)
        with pytest.raises(PermissionError):
            await daemon.handle("relay.discover", {"session_id": "s2"})

    asyncio.run(exercise())


def test_owner_can_stop_during_blocked_relay_startup():
    import threading

    entered, release = threading.Event(), threading.Event()
    daemon, _ = make_daemon()
    hands = make_fake_hands_core()
    original = hands.OwnerScopedRelay.start

    def slow_start(*args, **kwargs):
        entered.set()
        assert release.wait(5)
        return original(*args, **kwargs)

    hands.OwnerScopedRelay.start = slow_start

    async def exercise():
        with StubModules(make_fake_owner_judge(), hands):
            task = asyncio.create_task(daemon._relay_arm(arm_params()))
            assert await asyncio.to_thread(entered.wait, 5)
            try:
                status = await daemon._relay_status({"session_id": "s1"})
                assert status["sessions"][0]["state"] == "starting"
                assert (await daemon._relay_arm(arm_params()))["ok"] is False
                stopped = await daemon._relay_stop({"session_id": "s1"})
                assert stopped["ok"] is True
            finally:
                release.set()
            result = await task
            assert result["ok"] is False and "stopped during startup" in result["error"]
            assert hands.starts[0]["relay"].stopped_with == "owner_stop"
            assert not daemon._relay_sessions

    asyncio.run(exercise())


def test_arm_requires_explicit_finite_ttl():
    import copy

    for ttl in (None, True, 0, -1, float("inf")):
        params = copy.deepcopy(arm_params())
        if ttl is None:
            params.pop("ttl_seconds")
        else:
            params["ttl_seconds"] = ttl
        daemon, _ = make_daemon()
        with StubModules(make_fake_owner_judge(), make_fake_hands_core()):
            result = asyncio.run(daemon._relay_arm(params))
        assert result["ok"] is False and "ttl_seconds" in result["error"]


def test_owner_socket_arm_gate_and_discovery_use_kernel_principal(tmp_path):
    from assistant import ipc

    server, transport, a, b, judge_mod, params = _real_world()
    daemon, _ = make_daemon(transport=transport)
    daemon._ipc_method = ContextVar("socket-method", default=None)
    daemon._ipc_principal.set(None)
    socket_path = tmp_path / "owner.sock"

    async def exercise():
        with StubModules(judge_mod, sys.modules.get("assistant.hands.core")):
            listener = await ipc.serve(socket_path, daemon.handle)
            try:
                discovery = await asyncio.to_thread(ipc.call, socket_path, "relay.discover",
                                                    {"session_id": "s1", "uid": -1})
                assert discovery["ok"] and len(discovery["tabs"]) == 2
                invalid = dict(params)
                invalid.pop("pilot_evidence")
                invalid["uid"] = os.getuid()  # claimed UID is never authorization
                refusal = await asyncio.to_thread(ipc.call, socket_path, "relay.arm", invalid)
                assert refusal["ok"] is False and "pilot_required" in refusal["error"]
                armed = await asyncio.to_thread(ipc.call, socket_path, "relay.arm", params)
                assert armed["ok"] is True
                status = await asyncio.to_thread(ipc.call, socket_path, "relay.status",
                                                 {"session_id": "s1"})
                assert status["sessions"][0]["pilot_status"] == "owner_attested_not_independently_verified"
                stopped = await asyncio.to_thread(ipc.call, socket_path, "relay.stop",
                                                  {"session_id": "s1"})
                assert stopped["ok"] is True
                assert a.clicks == b.clicks == 0
            finally:
                listener.close()
                await listener.wait_closed()

    asyncio.run(exercise())


def test_relay_status_survives_concurrent_session_removal():
    import threading

    daemon, _ = make_daemon()
    entered, resume = threading.Event(), threading.Event()
    def slow_status(session_id):
        entered.set()
        assert resume.wait(5)
        return {"session_id": session_id, "attempts": {
            "confirmed": 0, "refused": 0, "uncertain": 0, "dispatched": 0}}
    daemon.relay_transport.status = slow_status
    daemon._relay_sessions["s1"] = {"transport": daemon.relay_transport, "relay": None,
                                     "state": "starting", "task": None}

    async def exercise():
        task = asyncio.create_task(daemon._relay_status({}))
        assert await asyncio.to_thread(entered.wait, 5)
        try:
            daemon._relay_sessions.clear()
        finally:
            resume.set()
        assert (await task)["sessions"][0]["session_id"] == "s1"

    asyncio.run(exercise())
