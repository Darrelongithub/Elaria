"""WATCH fail-closed / fail-dark regressions (issue #218).

The doubles are shaped like the real binding, because a string-role fake hid
the defect: PyGObject roles and states are IntEnums (``str(role)`` is a
number), content reads can fail, and events arrive through
``Atspi.EventListener``. No real bus, compositor or hardware is involved.
"""

from __future__ import annotations

import enum
import io
import json
import os
import socket
import sys
import tempfile
import threading
from types import SimpleNamespace as NS

import pytest

from assistant import _observation_linux as obs
from assistant import watch_store
from assistant.watch_ingest import Node as Element
from assistant.watch_ingest import Tombstone, ingest_delta, ingest_node
from assistant.watch_store import WatchStore, Window

CANARY = "WATCH-FAILDARK-CANARY"
RECT = [100, 50, 300, 200]


class Role(enum.IntEnum):
    """Values from at-spi2-core 2.54 ``atspi-constants.h``."""

    INVALID = 0
    FRAME = 23
    LABEL = 29
    PANEL = 39
    PASSWORD_TEXT = 40
    BUTTON = 43
    TERMINAL = 60
    UNKNOWN = 67
    EXTENDED = 70
    PARAGRAPH = 73
    APPLICATION = 75
    ENTRY = 79
    DOCUMENT_FRAME = 82
    DOCUMENT_WEB = 95
    STATIC = 116


class State(enum.IntEnum):
    ACTIVE = 1
    DEFUNCT = 6
    SHOWING = 25


class Coord(enum.IntEnum):
    SCREEN = 0
    WINDOW = 1


class Node:
    """One Atspi.Accessible. ``rect`` is window-relative."""

    def __init__(self, role=Role.PANEL, children=(), *, name="", rect=(0, 0, 10, 10),
                 states=(State.SHOWING,), pid=None):
        self.role = role
        self.children = list(children)
        self.name = name
        self.rect = rect
        self.states = states
        self.pid = pid

    def get_state_set(self):
        return NS(contains=lambda state: state in self.states)

    def get_role(self):
        return self.role

    def get_role_name(self):
        return self.role.name.lower().replace("_", " ")

    def get_name(self):
        return self.name

    def get_component_iface(self):
        return self

    def get_extents(self, coord_type):
        assert coord_type in ("window", Coord.WINDOW)
        return NS(**dict(zip(("x", "y", "width", "height"), self.rect)))

    def get_child_count(self):
        return len(self.children)

    def get_child_at_index(self, index):
        return self.children[index]

    def get_process_id(self):
        return self.pid


class Sealed(Node):
    """A node whose content must never be asked for."""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.reads = []

    def _forbidden(self, *args):
        self.reads.append(True)
        raise AssertionError(CANARY)

    get_name = get_description = get_text = get_value = _forbidden
    get_role_name = get_child_count = get_child_at_index = _forbidden


class Unplaced(Node):
    """An unidentified node with no geometry. Its content must never be asked for."""

    def __init__(self, children=()):
        super().__init__(Role.UNKNOWN, children)
        self.reads = []

    def _forbidden(self, *args):
        self.reads.append(True)
        raise AssertionError(CANARY)

    get_name = get_description = get_text = get_value = get_role_name = _forbidden

    def get_component_iface(self):
        return None


class Atspi:
    """The parts of the ``Atspi`` namespace the helper uses."""

    Role = Role
    StateType = State
    CoordType = Coord

    def __init__(self, *apps):
        self.desktop = Node(Role.PANEL, apps)
        self.callbacks = {}
        self.EventListener = NS(new=self._new_listener)

    def _new_listener(self, callback):
        def register(event_type):
            self.callbacks[event_type] = callback
            return True

        return NS(register=register)

    def init(self):
        return 0

    def get_desktop(self, index):
        return self.desktop

    def fire(self, event_type, source):
        self.callbacks[event_type](NS(type=event_type, source=source))


class Clock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now

    def advance(self, seconds):
        self.now += seconds


class Loop:
    """A few ticks, each a full debounce window apart."""

    def __init__(self, clock):
        self.clock = clock

    def run(self, tick, tick_ms):
        for _ in range(3):
            self.clock.advance(obs.COALESCE_S)
            if not tick():
                break


def _record(**overrides):
    return {"pid": 42, "app": "files", "title": "Files", "rect": list(RECT),
            "output": "eDP-1", "workspace": 1, "visible": True, "focus_rank": 0,
            **overrides}


def _frame(name="Files", children=(), **kwargs):
    return Node(Role.FRAME, children, name=name, **kwargs)


def _app(*windows, pid=42):
    return Node(Role.APPLICATION, windows, pid=pid)


def _leaves(count, **kwargs):
    return [Node(Role.BUTTON, name=f"b{i}", **kwargs) for i in range(count)]


def _panels(*sizes):
    return [Node(Role.PANEL, _leaves(size)) for size in sizes]


def _broken(method, *, result=None, error=None):
    """A node with one failing read."""
    node = Node(Role.PANEL)

    def read(*args):
        if error is not None:
            raise error
        return result

    setattr(node, method, read)
    return node


def _deltas(lines, kind):
    return [d for d in map(json.loads, lines) if d["type"] == kind]


def _child(atspi, records=None):
    """A session with the real AT-SPI source, started the way watch() does it."""
    clock, lines = Clock(), []
    records = {"0x1": _record()} if records is None else records
    session = obs.build_watch_session(
        emit=lines.append, atspi=atspi, socket_path="", snapshot=lambda: records, now=clock)
    session.start()
    session.sync()
    return session, lines, clock


def _settle(session, clock):
    clock.advance(obs.COALESCE_S)
    return session.tick()


def _walk(*children):
    return obs._walk_window_tree(_frame("Dialog", children), RECT, Atspi())[0]


def _store_window(key="w1", **overrides):
    fields = {"key": key, "pid": 42, "app": "files", "title": "Files",
              "rect": (0, 0, 300, 166), "output": "eDP-1", "workspace": 1,
              "visible": True, "focus_rank": 0, **overrides}
    return Window(**fields)


def _elements(key, count):
    return [Element(window=key, parent=None, role="button", rect=(0, 0, 1, 1), name="N")
            for _ in range(count)]


# ---------------------------------------------------------------------------
# password and unidentifiable roles
# ---------------------------------------------------------------------------
@pytest.mark.parametrize(
    "role", [Role.PASSWORD_TEXT, Role.INVALID, Role.UNKNOWN, Role.EXTENDED, 999],
    ids=["password", "invalid", "unknown", "extended", "unnamed-int"])
def test_child_never_reads_a_password_or_unidentifiable_node(role):
    assert str(Role.PASSWORD_TEXT) == "40"  # why str() of a role cannot work
    node = Sealed(role, name=CANARY, rect=(30, 60, 210, 32))
    rows = _walk(node)
    assert node.reads == []
    assert rows[1] == {
        "parent": 0, "role": "password text" if role == Role.PASSWORD_TEXT else "unknown",
        "rect": [130.0, 110.0, 210.0, 32.0], "sensitive": True}


def test_child_treats_an_unreadable_role_name_as_sensitive():
    node = Node(Role.ENTRY, name=CANARY)
    node.get_role_name = lambda: ""
    rows = _walk(node)
    assert rows[1]["sensitive"] is True
    assert "name" not in rows[1]


def test_password_canary_never_reaches_the_wire_or_the_store(journal_stream):
    secret = Node(Role.PASSWORD_TEXT, [Node(Role.LABEL, name=CANARY)], name=CANARY,
                  rect=(30, 60, 210, 32))
    session, lines, clock = _child(Atspi(_app(_frame(children=[secret]))))
    _settle(session, clock)
    delta = _deltas(lines, "nodes")[-1]
    assert delta["state"] == "live"
    store = WatchStore()
    store.upsert_window(_store_window("0x1"))
    store.apply_nodes("0x1", 1, [ingest_delta(row, "0x1") for row in delta["nodes"]])
    assert any(isinstance(element, Tombstone) for element in store.view())
    assert CANARY not in "".join(lines) + repr(store.view()) + journal_stream.getvalue()


@pytest.mark.parametrize(
    "role",
    [Role.PASSWORD_TEXT, NS(value_nick="password-text"), Role.UNKNOWN, Role.EXTENDED, 999, None],
    ids=["intenum", "genum", "unknown", "extended", "unnamed-int", "none"])
def test_daemon_filter_reads_enum_roles_and_fails_closed(role, journal_stream):
    node = Sealed(role, name=CANARY, rect=(30, 60, 210, 32))
    result = ingest_node(node, "w1")
    assert isinstance(result, Tombstone)
    assert node.reads == []
    assert CANARY not in repr(result) + journal_stream.getvalue()


@pytest.mark.parametrize("row", [
    {"role": "unknown", "sensitive": True},
    {"role": "entry", "sensitive": True},
    {"role": "unknown"},
    {"role": "extended"},
    {"role": ""},
    {},
], ids=["child-unknown", "child-flagged", "unknown", "extended", "empty", "absent"])
def test_daemon_filter_keeps_sensitive_and_unidentified_rows_as_tombstones(row, journal_stream):
    result = ingest_delta({**row, "name": CANARY, "rect": [0, 0, 10, 10]}, "w1")
    assert isinstance(result, Tombstone)
    assert CANARY not in repr(result) + journal_stream.getvalue()


TEXT_ROLES = [Role.LABEL, Role.STATIC, Role.PARAGRAPH, Role.TERMINAL, Role.DOCUMENT_FRAME,
              Role.DOCUMENT_WEB]


@pytest.mark.parametrize("role", TEXT_ROLES)
def test_daemon_filter_never_requests_a_geometry_only_name(role):
    node = Sealed(role, name=CANARY, rect=(30, 60, 210, 32))
    result = ingest_node(node, "w1")
    assert node.reads == []
    assert result == Element(window="w1", parent=None, name=None, rect=(30.0, 60.0, 210.0, 32.0),
                             role=role.name.lower().replace("_", " "))


def test_daemon_filter_never_requests_the_name_of_a_node_it_cannot_place():
    node = Sealed(Role.BUTTON, name=CANARY)
    node.get_component_iface = lambda: None
    assert ingest_node(node, "w1") is None
    assert node.reads == []


@pytest.mark.parametrize("role", TEXT_ROLES)
def test_text_bearing_roles_never_carry_a_name(role):
    node = Node(role)

    def forbidden():
        raise AssertionError(CANARY)

    node.get_name = forbidden
    row = _walk(node)[1]
    assert "name" not in row
    assert ingest_delta({**row, "name": CANARY}, "w1").name is None


# ---------------------------------------------------------------------------
# the one-shot per-ask read follows the same role rule
# ---------------------------------------------------------------------------
def _one_shot(monkeypatch, capsys, window):
    """``atspi()`` over one active window, invoked the way observation does it."""
    window.states = (State.ACTIVE, State.SHOWING)
    window.get_extents = lambda coord_type: NS(x=0, y=0, width=300, height=200)
    monkeypatch.setitem(sys.modules, "gi", NS(require_version=lambda *_: None))
    monkeypatch.setitem(sys.modules, "gi.repository", NS(Atspi=Atspi(_app(window))))
    monkeypatch.setattr(sys, "argv", ["helper", "atspi", "42", "100", "50", "300", "200"])
    assert obs.atspi() == 0
    return json.loads(capsys.readouterr().out)["rows"]


@pytest.mark.parametrize(
    "role", [Role.PASSWORD_TEXT, Role.INVALID, Role.UNKNOWN, Role.EXTENDED, 999],
    ids=["password", "invalid", "unknown", "extended", "unnamed-int"])
def test_one_shot_never_reads_a_password_or_unidentifiable_node(role, monkeypatch, capsys):
    node = Sealed(role, name=CANARY, rect=(30, 60, 210, 32))
    rows = _one_shot(monkeypatch, capsys, _frame(children=[node]))
    assert node.reads == []  # no name, role name or children
    assert rows[1] == ["", "password text" if role == Role.PASSWORD_TEXT else "unknown",
                       [130, 110, 210, 32], True]


def test_one_shot_treats_an_unreadable_role_name_as_sensitive(monkeypatch, capsys):
    node = Node(Role.ENTRY, name=CANARY)
    node.get_role_name = lambda: ""
    rows = _one_shot(monkeypatch, capsys, _frame(children=[node]))
    assert rows[1] == ["", "unknown", [100, 50, 10, 10], True]


def test_one_shot_reduces_an_unidentified_window_to_one_tombstone(monkeypatch, capsys):
    window = Sealed(Role.UNKNOWN, name=CANARY)
    rows = _one_shot(monkeypatch, capsys, window)
    assert rows == [["", "unknown", [100, 50, 300, 200], True]]
    assert window.reads == []


def test_one_shot_tombstones_all_below_an_unplaced_unidentified_node(monkeypatch, capsys):
    field = Sealed(Role.PASSWORD_TEXT, name=CANARY, rect=(30, 60, 210, 32))
    button = Sealed(Role.BUTTON, name=CANARY, rect=(5, 5, 50, 20))
    label = Sealed(Role.LABEL, name=CANARY, rect=(5, 40, 50, 20))
    inner = Unplaced([label])
    box = Unplaced([field, button, inner])
    rows = _one_shot(monkeypatch, capsys, _frame(children=[box]))
    assert rows[1:] == [["", "unknown", rect, True] for rect in
                        ([130, 110, 210, 32], [105, 55, 50, 20], [105, 90, 50, 20])]
    assert [node.reads for node in (box, field, button, inner, label)] == [[]] * 5


# ---------------------------------------------------------------------------
# incomplete and oversized trees
# ---------------------------------------------------------------------------
INCOMPLETE = {
    "257-rows": (lambda: _panels(150, 104), "node-cap"),
    "151-children": (lambda: _leaves(151), "child-cap"),
    "over-1000-visits": (
        lambda: [Node(Role.PANEL, _leaves(140, states=())) for _ in range(8)], "visit-cap"),
    "role-raises": (lambda: [_broken("get_role", error=RuntimeError(CANARY))], "read-error"),
    "name-raises": (lambda: [_broken("get_name", error=RuntimeError(CANARY))], "read-error"),
    "extents-raise": (
        lambda: [_broken("get_extents", error=RuntimeError(CANARY))], "read-error"),
    "child-is-null": (lambda: [None], "read-error"),
    "child-count-failed": (lambda: [_broken("get_child_count", result=-1)], "read-error"),
    "defunct-node": (lambda: [Node(Role.PANEL, states=(State.DEFUNCT,))], "read-error"),
    "unplaced-unidentified": (
        lambda: [Unplaced([Node(Role.PASSWORD_TEXT)])], "unplaced-node"),
}


@pytest.mark.parametrize("build, reason", INCOMPLETE.values(), ids=INCOMPLETE.keys())
def test_incomplete_tree_is_stale_never_live(build, reason):
    session, lines, clock = _child(Atspi(_app(_frame(children=build()))))
    _settle(session, clock)
    assert _deltas(lines, "nodes") == []
    assert _deltas(lines, "stale")[-1]["reason"] == reason
    assert CANARY not in "".join(lines)


@pytest.mark.parametrize("build, count", [
    (lambda: _panels(150, 103), 256),
    (lambda: _leaves(150), 151),
], ids=["256-rows", "150-children"])
def test_tree_exactly_at_the_caps_is_still_live(build, count):
    session, lines, clock = _child(Atspi(_app(_frame(children=build()))))
    _settle(session, clock)
    delta = _deltas(lines, "nodes")[-1]
    assert delta["state"] == "live"
    assert len(delta["nodes"]) == count


def test_unplaced_unidentified_leaf_does_not_darken_the_window():
    leaf = Unplaced()
    assert [row["role"] for row in _walk(leaf)] == ["frame"]
    assert leaf.reads == []


def test_truncated_delta_fits_the_line_cap_including_its_marks():
    row = {"parent": None, "role": "push button", "rect": [0.0, 0.0, 10.0, 10.0]}
    # Shift the cut point one byte at a time across more than a whole row.
    for extra in range(130):
        rows = [{**row, "name": "N" * extra}] + [{**row, "name": "N" * 40}] * 700
        clock, lines = Clock(), []
        session = obs.WatchSession(
            emit=lines.append, walk=lambda key, rows=rows: (rows, False), now=clock)
        session.on_window_event({"kind": "window", "key": "0x1", **_record()})
        session.on_node_event({"key": "0x1"})
        _settle(session, clock)
        assert len(lines[-1].encode()) <= obs.MAX_DELTA_BYTES, extra
        assert json.loads(lines[-1])["state"] == "stale"


def test_store_marks_an_over_cap_batch_stale():
    store = WatchStore()
    store.upsert_window(_store_window())
    assert store.apply_nodes("w1", 1, _elements("w1", 257)) is True
    assert store.is_stale("w1")
    assert store.view() == ()


def test_store_total_cap_eviction_terminates_past_an_empty_window(monkeypatch):
    journalled = []

    def bounded(*args, **kwargs):
        journalled.append(kwargs)
        assert len(journalled) < 20, "eviction is not making progress"

    monkeypatch.setattr(watch_store.journal_log, "log_event", bounded)
    monkeypatch.setattr(watch_store, "MAX_TOTAL_NODES", 4)
    store = WatchStore(now=Clock())
    for key in ("empty", "old", "new"):  # "empty" is the oldest-synced
        store.upsert_window(_store_window(key))
    store.apply_nodes("old", 1, _elements("old", 4))
    store.apply_nodes("new", 1, _elements("new", 4))
    assert store.total_nodes() == 4
    assert store.is_stale("old")


def test_identity_update_never_revives_a_stale_window():
    store = WatchStore()
    store.upsert_window(_store_window(seq=1))
    store.apply_nodes("w1", 2, _elements("w1", 1))
    store.mark_stale("w1")
    store.upsert_window(_store_window(seq=3, title="renamed"))
    assert store.is_stale("w1")
    assert store.view() == ()
    store.mark_live("w1")
    assert len(store.view()) == 1


def test_identity_update_after_a_lost_delta_is_stale():
    store = WatchStore()
    store.upsert_window(_store_window(seq=1))
    store.upsert_window(_store_window(seq=3))
    assert store.is_stale("w1")


@pytest.mark.parametrize("change", [{"rect": (5, 0, 300, 166)}, {"pid": 43}], ids=["rect", "pid"])
def test_store_drops_the_nodes_of_a_moved_or_replaced_window(change):
    store = WatchStore()
    store.upsert_window(_store_window(seq=1))
    store.apply_nodes("w1", 2, _elements("w1", 3))
    store.upsert_window(_store_window(seq=3))
    assert store.total_nodes() == 3  # an unchanged window keeps them
    store.upsert_window(_store_window(seq=4, **change))
    assert store.nodes_for_window("w1") == ()
    assert store.total_nodes() == 0


# ---------------------------------------------------------------------------
# AT-SPI source: startup, resolution, events, errors
# ---------------------------------------------------------------------------
def test_watch_starts_the_real_source_and_streams_a_live_tree():
    button = Node(Role.BUTTON, name="Cancel", rect=(10, 10, 80, 30))
    atspi = Atspi(_app(_frame(children=[button])))
    clock, lines = Clock(), []
    code = obs.watch(
        emit=lines.append, atspi=atspi, socket_path="", snapshot=lambda: {"0x1": _record()},
        loop=Loop(clock), stdout=io.StringIO(), stderr=io.StringIO(), now=clock)
    assert code == 0
    assert set(atspi.callbacks) == set(obs.WATCH_ATSPI_EVENTS)
    delta = _deltas(lines, "nodes")[-1]
    assert delta["state"] == "live"
    assert [row.get("name") for row in delta["nodes"]] == ["Files", "Cancel"]


def test_window_opened_after_startup_is_walked():
    records = {}
    session, lines, clock = _child(Atspi(_app(_frame())), records)
    records["0x1"] = _record()
    session.on_hypr_event("openwindow", "0x1,1,files,Files")
    _settle(session, clock)
    assert [row["name"] for row in _deltas(lines, "nodes")[-1]["nodes"]] == ["Files"]


def _unreadable_app():
    app = _app(_frame())
    app.get_child_count = _broken("get_child_count", error=RuntimeError(CANARY)).get_child_count
    return app


UNRESOLVABLE = {
    "no-app-with-pid": (lambda: [_app(_frame(), pid=7)], {}),
    "title-matches-nothing": (
        lambda: [_app(_frame("Other", [Node(Role.BUTTON, name=CANARY)]))], {}),
    "two-windows-same-title": (lambda: [_app(_frame(), _frame())], {}),
    "two-windows-no-title": (lambda: [_app(_frame(), _frame("Other"))], {"title": ""}),
    "pid-unknown": (lambda: [_app(_frame(), pid=0)], {"pid": 0}),
    "window-not-showing": (lambda: [_app(_frame(states=()))], {}),
    "app-unreadable": (lambda: [_unreadable_app()], {}),
}


@pytest.mark.parametrize("apps, overrides", UNRESOLVABLE.values(), ids=UNRESOLVABLE.keys())
def test_unresolvable_window_is_stale_not_live(apps, overrides):
    session, lines, clock = _child(Atspi(*apps()), {"0x1": _record(**overrides)})
    _settle(session, clock)
    assert _deltas(lines, "nodes") == []
    assert _deltas(lines, "stale")[-1]["reason"] == "unresolved"
    assert CANARY not in "".join(lines)


def test_window_matching_reads_the_role_before_the_name():
    window = Sealed(Role.PASSWORD_TEXT, name=CANARY)
    session, lines, clock = _child(Atspi(_app(window)))
    _settle(session, clock)
    assert window.reads == []
    assert _deltas(lines, "stale")[-1]["reason"] == "unresolved"


def test_event_rewalks_every_window_of_the_app():
    atspi = Atspi(_app(_frame("One"), _frame("Two")))
    session, lines, clock = _child(
        atspi, {"0x1": _record(title="One"), "0x2": _record(title="Two")})
    _settle(session, clock)
    del lines[:]
    atspi.fire("object:children-changed:add", Node(pid=42))
    _settle(session, clock)
    assert {delta["key"] for delta in _deltas(lines, "nodes")} == {"0x1", "0x2"}


def _no_bus(atspi):
    atspi.init = lambda: 2


def _no_desktop(atspi):
    atspi.get_desktop = _broken("get_name", error=RuntimeError(CANARY)).get_name


def _register_raises(atspi):
    atspi.EventListener = NS(new=_broken("get_name", error=RuntimeError(CANARY)).get_name)


def _register_refused(atspi):
    atspi.EventListener = NS(new=lambda callback: NS(register=lambda event_type: False))


@pytest.mark.parametrize("fault", [_no_bus, _no_desktop, _register_raises, _register_refused])
def test_atspi_startup_failure_goes_dark(fault):
    atspi = Atspi(_app(_frame()))
    fault(atspi)
    clock, lines, stderr = Clock(), [], io.StringIO()
    code = obs.watch(
        emit=lines.append, atspi=atspi, socket_path="", snapshot=lambda: {"0x1": _record()},
        loop=Loop(clock), stdout=io.StringIO(), stderr=stderr, now=clock)
    assert code == 1
    assert lines == []
    assert stderr.getvalue() == "watch.child lost=atspi-error\n"


def test_atspi_callback_never_raises_and_its_failure_goes_dark():
    atspi = Atspi(_app(_frame()))
    session, lines, clock = _child(atspi)
    _settle(session, clock)
    session.on_node_event = _broken("get_name", error=RuntimeError(CANARY)).get_name
    atspi.fire("object:bounds-changed", Node(pid=42))  # must not raise into GI
    assert session.tick() is False
    assert _deltas(lines, "stale")[-1]["reason"] == "atspi-error"
    assert CANARY not in "".join(lines)


# ---------------------------------------------------------------------------
# Hyprland source: bounded input, EOF and errors
# ---------------------------------------------------------------------------
def _hypr(payload):
    """Run the real socket2 reader against a server that sends then hangs up."""
    with tempfile.TemporaryDirectory(dir="/tmp") as folder:  # AF_UNIX paths are short
        path = os.path.join(folder, "s")
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as server:
            server.bind(path)
            server.listen(1)

            def serve():
                connection, _ = server.accept()
                with connection:
                    try:
                        connection.sendall(payload)
                    except OSError:
                        pass  # the reader refused the input and hung up

            thread = threading.Thread(target=serve, daemon=True)
            thread.start()
            clock, lines = Clock(), []
            session = obs.WatchSession(emit=lines.append, now=clock)
            source = obs.HyprlandSource(path, session)
            session.attach(source)
            session.on_window_event({"kind": "window", "key": "0x1", **_record()})
            source._run()  # returns once the stream ends or is refused
            thread.join(timeout=5)
    return session, source, lines


@pytest.mark.parametrize("payload, lost", [
    (b"", "socket-eof"),
    (b"activewindow>>files,Files\n", "socket-eof"),
    (b"not an event line\n", "bad-event"),
    (b"openwindow>>" + b"A" * 70_000, "bad-event"),
    (b"openwindow>>" + b"A" * 5_000 + b"\n", "bad-event"),
    (b"closewindow>>\n", "bad-event"),
    (b"workspace>>1\n" * 5_000, "event-overflow"),
], ids=["eof", "eof-after-events", "no-separator", "unterminated-line", "oversized-line",
        "no-address", "queue-overflow"])
def test_bad_or_finished_socket_input_goes_dark(payload, lost):
    session, source, lines = _hypr(payload)
    queued = source._queue.qsize()
    assert session.tick() is False
    assert queued <= obs.MAX_QUEUED_EVENTS
    assert session.lost == lost
    assert _deltas(lines, "stale") == [{"type": "stale", "key": "0x1", "seq": 2, "reason": lost}]
    # Dark for good: nothing after the loss can bring a window back.
    before = len(lines)
    session.on_hypr_event("openwindow", "0x2,1,files,Files")
    session.on_node_event({"key": "0x1"})
    session.sync()
    assert session.tick() is False
    assert len(lines) == before


def test_unreachable_socket_goes_dark():
    session = obs.WatchSession(emit=lambda line: None)
    source = obs.HyprlandSource("/nonexistent/.socket2.sock", session)
    session.attach(source)
    source._run()
    assert session.tick() is False
    assert session.lost == "socket-error"


# ---------------------------------------------------------------------------
# changes the child cannot describe, resync, and the main loop
# ---------------------------------------------------------------------------
def _walking_session(snapshot=None):
    clock, lines = Clock(), []
    session = obs.WatchSession(emit=lines.append, snapshot=snapshot, now=clock)
    session.walk = lambda key: obs._walk_window_tree(
        _frame(), session.windows()[key]["rect"], Atspi())
    session.on_window_event({"kind": "window", "key": "0x1", **_record()})
    session.on_node_event({"key": "0x1"})
    _settle(session, clock)
    assert _deltas(lines, "nodes")[-1]["state"] == "live"
    del lines[:]
    return session, lines, clock


def _assert_stays_dark(session, lines, clock, reason):
    session.on_node_event({"key": "0x1"})
    _settle(session, clock)
    assert _deltas(lines, "nodes") == []
    assert _deltas(lines, "stale")[0]["reason"] == reason


@pytest.mark.parametrize("name, detail", [
    ("windowtitle", "0x1"),  # Hyprland sends the address only
    ("movewindowv2", "0x1,2,2"),
    ("workspace", "2"),
    ("monitorremoved", "eDP-1"),
])
def test_change_without_a_fresh_record_is_stale_and_stays_stale(name, detail):
    session, lines, clock = _walking_session()
    session.on_hypr_event(name, detail)
    _assert_stays_dark(session, lines, clock, "window-changed")


def test_failed_resync_stales_every_window():
    def snapshot():
        raise RuntimeError(CANARY)

    session, lines, clock = _walking_session(snapshot)
    session.on_hypr_event("workspace", "2")
    _assert_stays_dark(session, lines, clock, "sync-error")


def test_resync_closes_a_window_whose_close_event_was_missed():
    session, lines, _ = _walking_session(dict)
    session.sync()
    assert [delta["key"] for delta in _deltas(lines, "close")] == ["0x1"]
    assert session.windows() == {}


def test_dropped_window_delta_is_exposed_by_a_rewalk():
    session, lines, clock = _walking_session()
    for _ in range(60):
        session._flood.admit("0x1", clock())
    session.on_window_event({"kind": "window", "key": "0x1", **_record(rect=[0, 0, 50, 50])})
    assert lines == []  # dropped, seq 3 burned
    _settle(session, clock)
    assert [delta["seq"] for delta in _deltas(lines, "nodes")] == [4]


def test_glib_loop_surfaces_a_tick_exception_instead_of_stalling():
    callbacks, quits = [], []

    def run():
        for callback in callbacks:
            try:
                callback()
            except Exception:  # noqa: S110 - PyGObject prints it and carries on
                pass

    loop = obs._GLibLoop.__new__(obs._GLibLoop)
    loop._glib = NS(timeout_add=lambda ms, callback: callbacks.append(callback))
    loop._loop = NS(run=run, quit=lambda: quits.append(True))

    def tick():
        raise obs.WatchClosed

    with pytest.raises(obs.WatchClosed):
        loop.run(tick, 50)
    assert quits == [True]


# ---------------------------------------------------------------------------
# disconnects: a bus that dies silently, and bounded drain amplification
# ---------------------------------------------------------------------------
def test_silent_bus_death_goes_dark_between_events():
    """No event ever announces a dead bus; the liveness probe must (issue #218)."""
    button = Node(Role.BUTTON, name="Cancel", rect=(10, 10, 80, 30))
    atspi = Atspi(_app(_frame(children=[button])))
    session, lines, clock = _child(atspi)
    _settle(session, clock)
    assert _deltas(lines, "nodes")[-1]["state"] == "live"

    def dead_bus(index):
        raise RuntimeError(CANARY)

    atspi.get_desktop = dead_bus
    clock.advance(obs.ATSPI_PROBE_S)
    assert session.tick() is False
    assert session.lost == "atspi-error"
    assert _deltas(lines, "stale")[-1]["reason"] == "atspi-error"
    # Dark for good: nothing after the loss can bring a window back.
    before = len(lines)
    session.on_node_event({"key": "0x1"})
    session.sync()
    assert session.tick() is False
    assert len(lines) == before


def test_workspace_flood_in_one_tick_coalesces_to_a_single_sync():
    """A full queue of workspace events must not amplify into a sync each.

    Before the fix, 1024 queued workspace events drained into 1024 full
    syncs — 131,072 lines / ~21 MB in ONE tick, which defeats the queue
    bound entirely (issue #218 bounded-buffering review).
    """
    clock = Clock()
    records = {f"0x{i:x}": _record() for i in range(1, 129)}  # the 128 cap
    lines: list[str] = []
    session = obs.WatchSession(emit=lines.append, snapshot=lambda: records, now=clock)
    source = obs.HyprlandSource("/nonexistent/.socket2.sock", session)
    session.attach(source)
    session.sync()
    assert len(lines) == 128
    for _ in range(obs.MAX_QUEUED_EVENTS):
        assert source._offer("workspace", "2") is True

    del lines[:]
    assert session.tick() is True
    deltas = _deltas(lines, "window")
    assert len(deltas) == 128          # ONE pass over the windows, not 1024
    assert {delta["seq"] for delta in deltas} == {2}
    assert source._queue.qsize() == 0
    assert session.lost is None


# ---------------------------------------------------------------------------
# realistic accessibility data: shaped like real applications, enum roles
# ---------------------------------------------------------------------------
def test_realistic_login_dialog_walks_to_tombstones_end_to_end(journal_stream):
    """GTK-shaped login dialog: child walk → wire → daemon filter → RAM store."""
    username = Node(Role.ENTRY, name="alice@example.com", rect=(20, 44, 260, 32))
    password_label = Node(Role.LABEL, name="Password", rect=(20, 84, 80, 18))
    password = Node(Role.PASSWORD_TEXT, name="LOGIN-CANARY-SECRET",
                    rect=(20, 104, 260, 32))
    login = Node(Role.BUTTON, name="Log In", rect=(20, 148, 90, 32))
    status = Node(Role.STATIC, name="Sign in to continue", rect=(20, 184, 200, 16))
    grid = Node(Role.PANEL, [username, password_label, password, login, status],
                rect=(8, 8, 284, 184))
    window = _frame("Sign in", [grid])
    atspi = Atspi(_app(window))
    session, lines, clock = _child(atspi, {"0x1": _record(title="Sign in")})
    _settle(session, clock)

    delta = _deltas(lines, "nodes")[-1]
    assert delta["state"] == "live"
    canary = "LOGIN-CANARY-SECRET"
    assert canary not in "".join(lines) + journal_stream.getvalue()

    store = WatchStore()
    store.upsert_window(_store_window("0x1", title="Sign in",
                                      seq=delta["seq"] - 1))
    applied = [ingest_delta(row, "0x1") for row in delta["nodes"]]
    assert all(item is not None for item in applied)
    assert store.apply_nodes("0x1", delta["seq"], applied) is True
    assert store.is_stale("0x1") is False

    stored = store.view()
    assert canary not in repr(stored)
    tombstones = [item for item in stored if isinstance(item, Tombstone)]
    assert [tombstone.role for tombstone in tombstones] == ["password text"]
    by_role = {item.role: item for item in stored if not item.sensitive}
    # D1: label and status text keep geometry only; controls keep names.
    assert by_role["label"].name is None
    assert by_role["static"].name is None
    assert by_role["entry"].name == "alice@example.com"
    assert by_role["button"].name == "Log In"

    # A realistic state change re-walks the window with a gap-free seq.
    del lines[:]
    atspi.fire("object:state-changed:showing", Node(pid=42))
    _settle(session, clock)
    second = _deltas(lines, "nodes")[-1]
    assert second["seq"] == delta["seq"] + 1
    assert store.apply_nodes("0x1", second["seq"],
                             [ingest_delta(row, "0x1") for row in second["nodes"]])
    assert store.is_stale("0x1") is False
    assert canary not in "".join(lines) + journal_stream.getvalue()


def test_realistic_long_list_window_goes_stale_never_live():
    """A file manager with hundreds of visible rows: over the caps, so the
    whole window is dark — never a truncated live tree, canary or not."""
    canary = "LIST-CANARY-SECRET"
    second = _leaves(140)
    second[0] = Node(Role.BUTTON, name=canary, rect=(0, 0, 10, 10))
    window = _frame(
        "Files",
        [Node(Role.PANEL, _leaves(140), rect=(4, 4, 292, 96)),
         Node(Role.PANEL, second, rect=(4, 104, 292, 96))],
    )
    session, lines, clock = _child(Atspi(_app(window)), {"0x1": _record(title="Files")})
    _settle(session, clock)
    assert _deltas(lines, "nodes") == []
    assert _deltas(lines, "stale")[-1]["reason"] == "node-cap"
    assert canary not in "".join(lines)


def test_realistic_dashed_role_name_is_classified_as_password():
    """PyGObject value_nick style names ("password-text") are sensitive."""
    node = Sealed(Role.ENTRY, name=CANARY, rect=(30, 60, 210, 32))
    node.get_role_name = lambda: "password-text"
    rows = _walk(node)
    assert node.reads == []  # the name is never requested
    assert rows[1] == {"parent": 0, "role": "password text",
                       "rect": [130.0, 110.0, 210.0, 32.0], "sensitive": True}


def test_store_clear_drops_everything_for_the_halt_path():
    """The BUILD-4 stop/lock halt path: clear() empties RAM in one call."""
    store = WatchStore()
    store.upsert_window(_store_window())
    assert store.apply_nodes("w1", 1, _elements("w1", 3)) is True
    assert store.total_nodes() == 3
    store.clear()
    assert store.window_count() == 0
    assert store.total_nodes() == 0
    assert store.view() == ()


def test_desktop_disappearing_after_a_live_tree_goes_dark():
    button = Node(Role.BUTTON, name="Cancel", rect=(10, 10, 80, 30))
    atspi = Atspi(_app(_frame(children=[button])))
    session, lines, clock = _child(atspi)
    _settle(session, clock)
    assert _deltas(lines, "nodes")[-1]["state"] == "live"
    atspi.get_desktop = lambda _index: None
    clock.advance(obs.ATSPI_PROBE_S)
    assert session.tick() is False
    assert session.lost == "atspi-error"
    assert _deltas(lines, "stale")[-1]["reason"] == "atspi-error"
