"""WATCH-BUILD-3 — the watcher child (design §4.1–4.2, §8.4).

No real bus in CI: every test drives the session with fake event sources and
a fake clock. The rail-1 canary (password nodes never read), the NDJSON ≤64 KiB
contract, the flood controls (token buckets, 200 ms coalescing, 5 s freeze),
broken-pipe exit, and stderr sanitisation are all asserted here.

WATCH-BUILD-2's filter/store suites stay green; nothing here enables
continuous watching or wires the child into the daemon.
"""

from __future__ import annotations

import ast
import io
import json
import resource
from pathlib import Path
from types import SimpleNamespace as NS

from assistant import _observation_linux as obs

REPO = Path(__file__).resolve().parents[1]
CHILD = REPO / "src/assistant/_observation_linux.py"

# The child is a standalone system-python script: it must not import the
# package (it cannot — GI lives in system python, the package in the venv).
# `gi` itself is the whole point of the child and is required.
FORBIDDEN_MODULES = frozenset({
    "assistant",
    "assistant.executor", "assistant.hands", "assistant.intents",
    "assistant.nus_pointer", "assistant.gemini_client", "assistant.live_client",
    "assistant.provider_router", "assistant.daemon", "assistant.store",
})
FORBIDDEN_STDLIB = frozenset({
    "http", "httpx", "requests", "urllib.request", "urllib.error",
    "subprocess", "ftplib", "telnetlib", "smtplib", "xmlrpc", "asyncio",
})


class FakeNode:
    """AT-SPI-like node. ``rect`` is window-relative; ``screen`` overrides."""

    def __init__(self, rect=(0, 0, 10, 10), *children, name="", role="frame",
                 states=("showing",), component=True, parent=None, pid=None):
        self.rect = rect
        self.children = children
        self.name = name
        self.role = role
        self.states = states
        self.component = component
        self.parent = parent
        self.pid = pid
        if pid is not None:
            self.get_process_id = lambda: pid

    def get_state_set(self):
        return NS(contains=self.states.__contains__)

    def get_role(self):
        return self.role

    get_role_name = get_role

    def get_name(self):
        return self.name

    def get_component_iface(self):
        return self if self.component else None

    def get_extents(self, coord_type):
        assert coord_type in ("screen", "window")
        return NS(**dict(zip(("x", "y", "width", "height"), self.rect)))

    def get_child_count(self):
        return len(self.children)

    def get_child_at_index(self, i):
        return self.children[i]

    def get_parent(self):
        return self.parent



class FakeAtspi:
    """Minimal Atspi stand-in (same shape the HW2 suite uses)."""

    class StateType:
        SHOWING = "showing"

    class CoordType:
        SCREEN = "screen"
        WINDOW = "window"

    class Role:
        PASSWORD_TEXT = "password text"

    def __init__(self, desktop=None):
        self.desktop = desktop
        self.registered: list[str] = []
        self.initialised = False
        self.EventListener = NS(new=self._new_listener)

    def _new_listener(self, callback):
        def register(event_type):
            self.registered.append(event_type)
            return True

        return NS(callback=callback, register=register)

    def init(self):
        self.initialised = True

    def get_desktop(self, index):
        return self.desktop


class FakeLoop:
    """Runs the debounce tick a bounded number of times, then returns."""

    def __init__(self, ticks=4):
        self.ticks = ticks
        self.ran = False
        self.tick_ms = None

    def run(self, tick, tick_ms):
        self.ran = True
        self.tick_ms = tick_ms
        for _ in range(self.ticks):
            if not tick():
                break

    def quit(self):
        pass


class Clock:
    def __init__(self, start=1000.0):
        self.now = start

    def __call__(self):
        return self.now

    def advance(self, seconds):
        self.now += seconds


def _session(*, clock=None, snapshot=None, walk=None, emit=None, flood=None):
    lines: list[str] = []
    session = obs.WatchSession(
        emit=emit if emit is not None else lines.append,
        walk=walk, snapshot=snapshot,
        flood=flood if flood is not None else obs.FloodGate(now=clock or Clock()),
        now=clock or Clock(),
    )
    return session, lines


def _window(key="0x1", **kw):
    base = {"pid": 42, "app": "Files", "title": "Files",
            "rect": [100, 50, 300, 166], "output": "eDP-1", "workspace": 1,
            "visible": True, "focus_rank": 0}
    base.update(kw)
    return base


def _parse(lines):
    return [json.loads(line) for line in lines]


# ---------------------------------------------------------------------------
# subscription contract (rail 1): structural events only
# ---------------------------------------------------------------------------
def test_watch_subscribes_structural_events_only():
    assert "object:children-changed:add" in obs.WATCH_ATSPI_EVENTS
    assert "object:property-change:accessible-name" in obs.WATCH_ATSPI_EVENTS
    assert "object:state-changed:showing" in obs.WATCH_ATSPI_EVENTS
    for event_type in obs.WATCH_ATSPI_EVENTS:
        assert "text" not in event_type, event_type
    assert set(obs.WATCH_ATSPI_NEVER) == {
        "object:text-changed:*", "object:text-selection-changed"}
    # The never-list is exactly the text payload family.
    assert all("text" in event for event in obs.WATCH_ATSPI_NEVER)


def test_atspi_source_registers_exactly_the_structural_set():
    session, _ = _session()
    atspi = FakeAtspi(desktop=None)
    source = obs.AtspiSource(atspi, session)
    source.start()
    assert session.lost is None
    # One registration per structural event, no text event among them, and
    # every listener is kept alive.
    assert len(atspi.registered) == len(obs.WATCH_ATSPI_EVENTS)
    assert set(atspi.registered) == set(obs.WATCH_ATSPI_EVENTS)
    assert len(source._subscriptions) == len(obs.WATCH_ATSPI_EVENTS)


# ---------------------------------------------------------------------------
# NDJSON contract
# ---------------------------------------------------------------------------
def test_delta_is_compact_ndjson_under_64k():
    line = obs.encode_delta({"type": "window", "key": "0x1", "seq": 1,
                             "title": "Café — 家"})
    assert line == json.dumps(json.loads(line), separators=(",", ":"),
                              ensure_ascii=True, sort_keys=True)
    assert "\n" not in line
    assert line.encode("utf-8") == line.encode("ascii")
    assert len(line.encode("utf-8")) <= obs.MAX_DELTA_BYTES


def test_oversized_nodes_delta_is_truncated_and_marked_stale():
    clock = Clock()
    big = [{"parent": None, "role": "push button",
            "rect": [0, 0, 10, 10], "name": "N" * 64} for _ in range(5000)]
    session, lines = _session(clock=clock, walk=lambda key: (big, False))
    session.on_window_event({"kind": "window", "key": "0x1", **_window()})
    session.on_node_event({"kind": "node", "key": "0x1"})
    clock.advance(obs.COALESCE_S)
    assert session.tick() is True
    nodes = [d for d in _parse(lines) if d["type"] == "nodes"]
    assert len(nodes) == 1
    delta = nodes[0]
    assert delta["truncated"] is True
    assert delta["state"] == "stale"
    assert len(delta["nodes"]) < len(big)
    assert len(obs.encode_delta(delta).encode("utf-8")) <= obs.MAX_DELTA_BYTES
    assert session.truncated == 1


def test_small_nodes_delta_is_not_truncated():
    clock = Clock()
    rows = [{"parent": None, "role": "push button",
             "rect": [0, 0, 10, 10], "name": "Cancel"}]
    session, lines = _session(clock=clock, walk=lambda key: (rows, False))
    session.on_window_event({"kind": "window", "key": "0x1", **_window()})
    session.on_node_event({"kind": "node", "key": "0x1"})
    clock.advance(obs.COALESCE_S)
    session.tick()
    delta = next(d for d in _parse(lines) if d["type"] == "nodes")
    assert "truncated" not in delta
    assert delta["state"] == "live"
    assert delta["nodes"] == rows


# ---------------------------------------------------------------------------
# flood controls (§8.4)
# ---------------------------------------------------------------------------
def test_per_window_token_bucket_caps_at_50_events_per_second():
    clock = Clock()
    gate = obs.FloodGate(now=clock)
    assert all(gate.admit("w1", clock()) for _ in range(50))
    assert gate.admit("w1", clock()) is False
    assert gate.dropped == 1
    # A different window has its own bucket.
    assert gate.admit("w2", clock()) is True
    # Refill: 0.1 s at 50/s = 5 tokens.
    clock.advance(0.1)
    assert all(gate.admit("w1", clock()) for _ in range(5))
    assert gate.admit("w1", clock()) is False


def test_global_token_bucket_caps_at_300_events_per_second():
    clock = Clock()
    gate = obs.FloodGate(now=clock)
    admitted = sum(gate.admit(f"w{i}", clock()) for i in range(400))
    assert admitted == 300
    assert gate.dropped == 100


def test_coalescing_one_rewalk_per_200ms_debounce():
    clock = Clock()
    walks: list[str] = []
    session, lines = _session(
        clock=clock, walk=lambda key: (walks.append(key) or [], False))
    session.on_window_event({"kind": "window", "key": "0x1", **_window()})
    for _ in range(25):
        session.on_node_event({"kind": "node", "key": "0x1"})
        clock.advance(0.005)          # 25 × 5 ms = 125 ms < 200 ms
        session.tick()
    assert walks == []                # nothing due yet
    clock.advance(obs.COALESCE_S)
    session.tick()
    assert walks == ["0x1"]           # exactly one re-walk
    nodes = [d for d in _parse(lines) if d["type"] == "nodes"]
    assert len(nodes) == 1


def test_sustained_flood_freezes_the_window_after_5s():
    clock = Clock()
    session, lines = _session(clock=clock, walk=lambda key: ([], False))
    session.on_window_event({"kind": "window", "key": "0x1", **_window()})
    # Drive the window past its bucket every 5 ms for 6 s.
    for _ in range(1200):
        session.on_node_event({"kind": "node", "key": "0x1"})
        clock.advance(0.005)
        session.tick()
    stale = [d for d in _parse(lines) if d["type"] == "stale"]
    assert len(stale) == 1
    assert stale[0]["reason"] == "flood"
    assert session._flood.is_frozen("0x1") is True
    assert session._flood.dropped > 0
    # Frozen: no further re-walks, no further node deltas.
    before = len(lines)
    for _ in range(10):
        session.on_node_event({"kind": "node", "key": "0x1"})
        clock.advance(0.005)
        session.tick()
    assert len(lines) == before


# ---------------------------------------------------------------------------
# window lifecycle + seq
# ---------------------------------------------------------------------------
def test_window_event_emits_identity_delta_with_increasing_seq():
    clock = Clock()
    session, lines = _session(clock=clock)
    session.on_window_event({"kind": "window", "key": "0x1", **_window()})
    session.on_window_event({"kind": "window", "key": "0x1",
                             **_window(title="Files — Home")})
    deltas = _parse(lines)
    assert [d["seq"] for d in deltas] == [1, 2]
    assert deltas[0]["type"] == "window"
    assert deltas[0]["key"] == "0x1"
    assert deltas[0]["pid"] == 42
    assert deltas[0]["rect"] == [100.0, 50.0, 300.0, 166.0]
    assert deltas[1]["title"] == "Files — Home"


def test_close_event_drops_the_window_and_forgets_its_flood_state():
    clock = Clock()
    session, lines = _session(clock=clock)
    session.on_window_event({"kind": "window", "key": "0x1", **_window()})
    session.on_window_event({"kind": "close", "key": "0x1"})
    assert session.windows() == {}
    assert _parse(lines)[-1] == {"type": "close", "key": "0x1", "seq": 2}
    assert session._flood.is_frozen("0x1") is False


def test_dropped_window_event_leaves_a_seq_gap():
    clock = Clock()
    gate = obs.FloodGate(now=clock)
    session, lines = _session(clock=clock, flood=gate)
    session.on_window_event({"kind": "window", "key": "0x1", **_window()})
    # Exhaust the bucket, then a second identity delta is dropped.
    for _ in range(50):
        gate.admit("0x1", clock())
    session.on_window_event({"kind": "window", "key": "0x1",
                             **_window(title="second")})
    assert [d["seq"] for d in _parse(lines)] == [1]   # seq 2 burned, unseen
    clock.advance(1.0)
    session.on_window_event({"kind": "window", "key": "0x1",
                             **_window(title="third")})
    assert [d["seq"] for d in _parse(lines)] == [1, 3]  # gap at 2 → stale


def test_sync_emits_identity_for_every_window_and_marks_dirty():
    clock = Clock()
    walks: list[str] = []
    snapshot = lambda: {"0x1": _window("0x1"), "0x2": _window("0x2", pid=43)}
    session, lines = _session(
        clock=clock, snapshot=snapshot,
        walk=lambda key: (walks.append(key) or [], False))
    session.sync()
    assert [d["seq"] for d in _parse(lines)] == [1, 1]   # per-window seq
    assert {d["key"] for d in _parse(lines)} == {"0x1", "0x2"}
    clock.advance(obs.COALESCE_S)
    session.tick()
    assert sorted(walks) == ["0x1", "0x2"]


def test_hypr_socket_events_map_to_window_deltas():
    clock = Clock()
    snapshot = lambda: {"0x1": _window("0x1")}
    session, lines = _session(clock=clock, snapshot=snapshot)
    session.on_hypr_event("openwindow", "0x1,1,Files,Files")
    session.on_hypr_event("windowtitle", "0x1,Files — Home")
    session.on_hypr_event("closewindow", "0x1")
    session.on_hypr_event("notanevent", "0x1")
    deltas = _parse(lines)
    assert [d["type"] for d in deltas] == ["window", "window", "close"]
    assert deltas[1]["title"] == "Files — Home"


def test_openwindow_without_snapshot_still_emits_identity():
    clock = Clock()
    session, lines = _session(clock=clock)
    # socket2 payload (Hyprland 0.57): address,workspace,class,title
    session.on_hypr_event("openwindow", "0x9,3,firefox,Mail, draft, 2")
    delta = _parse(lines)[0]
    assert delta["key"] == "0x9"
    assert delta["app"] == "firefox"
    assert delta["title"] == "Mail, draft, 2"  # commas stay in the title
    assert delta["workspace"] == 3
    # The event carries neither: they must not be filled from other fields.
    assert delta["pid"] == 0
    assert delta["output"] == ""


# ---------------------------------------------------------------------------
# rail 1 canary: password nodes are never read
# ---------------------------------------------------------------------------
def test_password_node_never_read_in_walk(journal_stream):
    accesses: list[str] = []
    canary = "WATCH-BUILD-3-PRIVATE-CANARY"

    class Password(FakeNode):
        def forbidden(self, *args):
            accesses.append(canary)
            raise AssertionError(canary)

        get_name = get_description = get_text = get_value = forbidden
        get_text_iface = get_editable_text_iface = get_value_iface = forbidden
        get_role_name = get_child_count = get_child_at_index = forbidden

    password = Password((30, 60, 210, 32), name=canary, role="password text")
    window = FakeNode((0, 0, 300, 166), password, name="Dialog", role="dialog",
                      states=("showing",))
    rows, escaped = obs._walk_window_tree(window, [100, 50, 300, 166], FakeAtspi())
    assert accesses == []
    assert escaped is False
    assert canary not in repr(rows)
    assert canary not in journal_stream.getvalue()
    # window row + tombstone; the tombstone has no name key at all.
    assert len(rows) == 2
    tombstone = rows[1]
    assert tombstone["sensitive"] is True
    assert tombstone["role"] == "password text"
    assert "name" not in tombstone
    assert tombstone["rect"] == [130.0, 110.0, 210.0, 32.0]


def test_walk_is_geometry_only_for_d1_roles_and_caps_names():
    label = FakeNode((0, 0, 54, 20), name="Displayed", role="label")
    button = FakeNode((0, 0, 80, 36), name="Cancel" * 30, role="push button")
    window = FakeNode((0, 0, 300, 166), label, button)
    rows, escaped = obs._walk_window_tree(window, [0, 0, 300, 166], FakeAtspi())
    assert escaped is False
    by_role = {row["role"]: row for row in rows}
    assert "name" not in by_role["label"]
    assert by_role["push button"]["name"].startswith("Cancel")
    assert len(by_role["push button"]["name"]) == 64


def test_walk_skips_non_showing_and_reports_escape():
    hidden = FakeNode((0, 0, 10, 10), name="Hidden", role="push button",
                      states=("active",))
    outside = FakeNode((280, 145, 30, 30), name="Outside", role="push button")
    window = FakeNode((0, 0, 300, 166), hidden, outside)
    rows, escaped = obs._walk_window_tree(window, [0, 0, 300, 166], FakeAtspi())
    assert escaped is True
    assert rows == []


def test_escaped_tree_emits_stale_not_a_partial_map():
    clock = Clock()
    outside = FakeNode((280, 145, 30, 30), name="Outside", role="push button")
    window_node = FakeNode((0, 0, 300, 166), outside)

    def walk(key):
        return obs._walk_window_tree(window_node, [0, 0, 300, 166], FakeAtspi())

    session, lines = _session(clock=clock, walk=walk)
    session.on_window_event({"kind": "window", "key": "0x1", **_window()})
    session.on_node_event({"kind": "node", "key": "0x1"})
    clock.advance(obs.COALESCE_S)
    session.tick()
    delta = _parse(lines)[-1]
    assert delta["type"] == "stale"
    assert delta["reason"] == "tree-escape"
    assert not [d for d in _parse(lines) if d["type"] == "nodes"]


# ---------------------------------------------------------------------------
# broken pipe + hardening + sanitised stderr
# ---------------------------------------------------------------------------
def test_broken_pipe_exits_cleanly_without_a_traceback():
    clock = Clock()
    stderr = io.StringIO()

    def boom(line):
        raise BrokenPipeError(32, "broken pipe")

    code = obs.watch(
        emit=boom, atspi=FakeAtspi(desktop=None), socket_path=None,
        snapshot=lambda: {"0x1": _window("0x1")}, loop=FakeLoop(),
        stdout=io.StringIO(), stderr=stderr, now=clock)
    assert code == 0
    text = stderr.getvalue()
    assert "watch.child" not in text
    assert "BrokenPipeError" not in text
    assert "Traceback" not in text


def test_watch_error_is_sanitised_to_a_type_name_only():
    clock = Clock()

    class BoomLoop:
        def run(self, tick, tick_ms):
            raise RuntimeError("WATCH-BUILD-3-STDERR-CANARY")

        def quit(self):
            pass

    stderr = io.StringIO()
    code = obs.watch(
        emit=lambda line: None, atspi=FakeAtspi(desktop=None), socket_path=None,
        snapshot=dict, loop=BoomLoop(), stdout=io.StringIO(),
        stderr=stderr, now=clock)
    assert code == 1
    text = stderr.getvalue()
    assert "watch.child error=RuntimeError" in text
    assert "WATCH-BUILD-3-STDERR-CANARY" not in text
    assert "Traceback" not in text


def test_harden_zeroes_core_limit_and_dumpable():
    obs._harden()
    soft, hard = resource.getrlimit(resource.RLIMIT_CORE)
    assert soft == 0 and hard == 0


def test_watch_runs_a_full_sync_then_the_debounce():
    clock = Clock()
    loop = FakeLoop(ticks=3)
    snapshot = lambda: {"0x1": _window("0x1")}
    lines: list[str] = []
    code = obs.watch(
        emit=lines.append, atspi=FakeAtspi(desktop=None), socket_path=None,
        snapshot=snapshot, loop=loop, stdout=io.StringIO(),
        stderr=io.StringIO(), now=clock)
    assert code == 0
    assert loop.ran is True
    assert loop.tick_ms == 50
    assert [d["type"] for d in _parse(lines)] == ["window"]


# ---------------------------------------------------------------------------
# rail 4: the child is a standalone source, not an authority
# ---------------------------------------------------------------------------
def _imports(path: Path) -> set[str]:
    tree = ast.parse(path.read_text(), filename=str(path))
    out: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            out.add(node.module or "")
        elif isinstance(node, ast.Import):
            for alias in node.names:
                out.add(alias.name)
    return out


def test_child_imports_no_package_and_no_provider_client():
    imported = _imports(CHILD)
    offenders = {m for m in imported
                 if m.split(".")[0] in FORBIDDEN_MODULES
                 or m.split(".")[0] in FORBIDDEN_STDLIB}
    assert not offenders, f"child imports forbidden: {offenders}"
    source = CHILD.read_text()
    for needle in ("gemini_client", "live_client", "provider_router",
                   "requests.", "httpx", "assistant.daemon", "urlopen",
                   "AF_INET", "create_connection"):
        assert needle not in source, needle
    # The only socket is the Hyprland socket2 (AF_UNIX); no TCP surface.
    assert "socket.AF_UNIX" in source


def test_child_is_not_wired_into_the_daemon_yet():
    """BUILD-3 ships the child only: no supervisor, no daemon spawn."""
    for name in ("daemon.py", "cli.py"):
        source = (REPO / "src/assistant" / name).read_text()
        for needle in ("WatchSupervisor", "watch.state", "watch_ingest",
                       "watch_store"):
            assert needle not in source, f"{name} references {needle}"


# ---------------------------------------------------------------------------
# end to end with fake event sources
# ---------------------------------------------------------------------------
def test_end_to_end_fake_sources_stream_gap_free_deltas():
    clock = Clock()
    canary = "WATCH-BUILD-3-E2E-CANARY"
    button = FakeNode((210, 120, 75, 32), name="Cancel", role="push button")
    secret = FakeNode((30, 60, 210, 32), name=canary, role="password text")
    window_node = FakeNode((0, 0, 300, 166), button, secret, name="Dialog",
                           role="dialog")
    snapshot = lambda: {"0x1": _window("0x1")}

    def walk(key):
        return obs._walk_window_tree(window_node, [100, 50, 300, 166], FakeAtspi())

    session, lines = _session(clock=clock, snapshot=snapshot, walk=walk)
    session.sync()
    session.on_hypr_event("windowtitle", "0x1,Dialog")
    session.on_node_event({"kind": "node", "key": "0x1"})
    clock.advance(obs.COALESCE_S)
    session.tick()
    deltas = _parse(lines)
    assert [d["type"] for d in deltas] == ["window", "window", "nodes"]
    assert [d["seq"] for d in deltas] == [1, 2, 3]   # gap-free
    assert canary not in "\n".join(lines)
    rows = deltas[-1]["nodes"]
    assert any(row.get("sensitive") for row in rows)
    assert all(canary not in json.dumps(row) for row in rows)
    # Every line is valid NDJSON under the cap.
    for line in lines:
        assert len(line.encode("utf-8")) <= obs.MAX_DELTA_BYTES
        assert json.loads(line)


def test_atspi_resolve_matches_a_tracked_window_by_pid():
    session, _ = _session()
    session.on_window_event({"kind": "window", "key": "0x1",
                             **_window("0x1", pid=4242)})
    app = FakeNode(None, pid=4242)
    window = FakeNode((0, 0, 300, 166), parent=app)
    leaf = FakeNode((10, 10, 10, 10), parent=window)
    source = obs.AtspiSource(FakeAtspi(desktop=None), session)
    assert source.resolve(leaf) == "0x1"
    assert source.resolve(FakeNode(None, parent=None)) is None
