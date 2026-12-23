"""System-Python GI bridge (Fedora python3-gobject + at-spi2-core).

Two modes today: the one-shot `atspi` tree read (per ask) and `portal`
(pixels). WATCH-BUILD-3 adds `watch`: a long-running child that walks AT-SPI
windows and streams NDJSON deltas on stdout. It is a SOURCE, never an
authority (DISPATCH-WATCH rail 4) — the daemon owns the store, the SECRET
screen and every stop decision (WATCH-BUILD-4).
"""
import json
import os
import queue
import socket
import stat
import sys
import threading
import time
import uuid
from collections import Counter
from pathlib import Path
from urllib.parse import unquote, urlsplit


def portal():
    try:
        from gi.repository import Gio, GLib
    except ImportError:
        return 3
    try:
        bus = Gio.bus_get_sync(Gio.BusType.SESSION, None)
    except GLib.Error:
        return 3
    service = 'org.freedesktop.portal.Desktop'
    token = 'elaria_' + uuid.uuid4().hex
    sender = bus.get_unique_name()[1:].replace('.', '_')
    request = f'/org/freedesktop/portal/desktop/request/{sender}/{token}'
    loop = GLib.MainLoop()
    response = []

    def received(*args):
        response.extend(args[5].unpack())
        loop.quit()

    subscription = bus.signal_subscribe(service, 'org.freedesktop.portal.Request',
                                        'Response', request, None, Gio.DBusSignalFlags.NONE,
                                        received)
    try:
        returned = bus.call_sync(service, '/org/freedesktop/portal/desktop',
                                 'org.freedesktop.portal.Screenshot', 'Screenshot',
                                 GLib.Variant('(sa{sv})', ('', {
                                     'handle_token': GLib.Variant('s', token),
                                     'modal': GLib.Variant('b', False),
                                     'interactive': GLib.Variant('b', False),
                                 })), GLib.VariantType.new('(o)'),
                                 Gio.DBusCallFlags.NONE, 3000, None).unpack()[0]
        if returned != request:
            return 1
        GLib.timeout_add_seconds(12, lambda: (loop.quit(), False)[1])
        loop.run()
        if not response:
            bus.call_sync(service, request, 'org.freedesktop.portal.Request', 'Close',
                          None, None, Gio.DBusCallFlags.NONE, 1000, None)
            return 1
        if response[0] != 0:
            return 1
        uri = urlsplit(response[1]['uri'])
        if uri.scheme != 'file' or uri.netloc or not uri.path.startswith('/'):
            return 1
        path = Path(unquote(uri.path))
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd, 'rb') as stream:
            info = os.fstat(stream.fileno())
            if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid():
                return 1
            path.unlink()
            sys.stdout.buffer.write(stream.read(32 * 1024 * 1024 + 1))
        return 0
    except GLib.Error as exc:
        name = Gio.DBusError.get_remote_error(exc)
        return 3 if name in {'org.freedesktop.DBus.Error.ServiceUnknown',
                             'org.freedesktop.DBus.Error.UnknownMethod',
                             'org.freedesktop.DBus.Error.UnknownInterface'} else 1
    finally:
        bus.signal_unsubscribe(subscription)


#: One-shot per-ask read caps (issue #240). Hitting any of them, or any
#: null/failed/unreadable node, fails the WHOLE read closed: the rows are
#: discarded and an explicit ``incomplete`` reason travels with the JSON, so
#: no caller can mistake a truncated tree for a complete one. The child and
#: visit budgets are the watch walk's shared ``MAX_CHILDREN`` /
#: ``MAX_WALK_VISITED`` (defined below; both are module-level constants).
ONESHOT_MAX_ROWS = 150


def atspi():
    import gi
    gi.require_version('Atspi', '2.0')
    from gi.repository import Atspi

    pid, *window_bounds = map(int, sys.argv[2:])
    Atspi.init()
    desktop = Atspi.get_desktop(0)
    x, y, width, height = window_bounds
    tolerance = 8
    reasons = Counter()
    candidates = []
    rows = []
    incomplete = None
    escaped = False
    try:
        desktop_count = desktop.get_child_count()
        if desktop_count < 0:
            raise RuntimeError("unreadable desktop")
        for i in range(desktop_count):
            app = desktop.get_child_at_index(i)
            if app.get_process_id() != pid:
                continue
            app_count = app.get_child_count()
            if app_count < 0:
                raise RuntimeError("unreadable application")
            for j in range(app_count):
                window = app.get_child_at_index(j)
                if not window.get_state_set().contains(Atspi.StateType.ACTIVE):
                    reasons['inactive'] += 1
                    continue
                component = window.get_component_iface()
                if component is None:
                    reasons['no_component'] += 1
                    continue
                r = component.get_extents(Atspi.CoordType.SCREEN)
                if (min(r.width, r.height, width, height) <= 0
                        or abs(r.width - width) > tolerance or abs(r.height - height) > tolerance):
                    reasons['size_mismatch'] += 1
                elif abs(r.x - x) <= tolerance and abs(r.y - y) <= tolerance:
                    candidates.append((window, (r.x, r.y, r.width, r.height), 0, 0))
                elif abs(r.x) <= tolerance and abs(r.y) <= tolerance:
                    # Some Wayland toolkits return window-relative extents for SCREEN.
                    candidates.append((window, (r.x, r.y, r.width, r.height), x, y))
                else:
                    reasons['origin_mismatch'] += 1

        if len(candidates) > 1:
            reasons['ambiguous'] = len(candidates)
        elif not candidates and not reasons:
            reasons['no_pid_windows'] = 1
        if len(candidates) != 1:
            # No unambiguous window means no tree was inspected. An empty
            # list is not evidence that pixel targets avoid sensitive UI.
            incomplete = 'window-unresolved'
        if len(candidates) == 1:
            window, screen_rect, dx, dy = candidates[0]
            screen_x, screen_y, window_width, window_height = screen_rect
            window_rect = (screen_x + dx, screen_y + dy, window_width, window_height)
            window_x, window_y = window_rect[:2]
            stack = [(window, True, False)]
            visited = 0
            while stack:
                node, is_window, sealed = stack.pop()
                visited += 1
                if visited > MAX_WALK_VISITED:
                    incomplete = 'visit-cap'
                    break
                if node is None:
                    # AT-SPI returns NULL when a child lookup fails: an
                    # unseen node could hold anything, password included.
                    incomplete = 'read-error'
                    break
                states = node.get_state_set()
                if not states.contains(Atspi.StateType.SHOWING):
                    continue
                # Decide sensitivity before requesting any accessible content. A
                # password field, a role that identifies nothing, and anything in
                # a sealed subtree (see below) keep only a geometry tombstone,
                # with a canonical role (not node text).
                sensitive, role = (True, 'unknown') if sealed else _classify_role(node, Atspi)
                rect = None
                component = node.get_component_iface()
                if component:
                    # SCREEN is needed to validate and place the top-level window.
                    # GTK/Wayland can report every descendant at SCREEN origin, so
                    # obtain descendants in WINDOW coordinates and translate them
                    # from the accepted top-level window origin instead.
                    if is_window:
                        rx, ry, rw, rh = screen_rect
                    else:
                        r = component.get_extents(Atspi.CoordType.WINDOW)
                        rx, ry, rw, rh = r.x, r.y, r.width, r.height
                    if rw > 0 and rh > 0 and rx != -2147483648 and ry != -2147483648:
                        if is_window:
                            rect = [rx + dx, ry + dy, rw, rh]
                        else:
                            rect = [window_x + rx, window_y + ry, rw, rh]
                            if not (window_x <= rect[0] and window_y <= rect[1]
                                    and rect[0] + rect[2] <= window_x + window_width
                                    and rect[1] + rect[3] <= window_y + window_height):
                                reasons['descendant_outside_window'] += 1
                                escaped = True
                                rect = None
                if rect is not None:
                    if len(rows) >= ONESHOT_MAX_ROWS:
                        # The row cap used to drop rows silently; a password
                        # tombstone beyond it vanished while the read looked
                        # complete. Fail the whole read closed instead.
                        incomplete = 'node-cap'
                        break
                    rows.append(['' if sensitive else node.get_name()[:256],
                                 role, rect, sensitive])
                # Do not expose content through descendants of a password or
                # unidentified node. An unidentified one with no tombstone to
                # cover it is walked sealed: what is below gets tombstones,
                # never reads.
                if role == 'password text' or (sensitive and rect is not None):
                    continue
                count = node.get_child_count()
                if count < 0:  # AT-SPI reports a failed read as -1
                    incomplete = 'read-error'
                    break
                if count > MAX_CHILDREN:
                    incomplete = 'child-cap'
                    break
                # Never queue more than the visit budget can still cover.
                if visited + len(stack) + count > MAX_WALK_VISITED:
                    incomplete = 'visit-cap'
                    break
                stack.extend((node.get_child_at_index(k), False, sensitive)
                             for k in reversed(range(count)))
    except Exception:
        # Any failed read (get_name, get_extents, get_role, ...) means the
        # tree is not complete. Never let a traceback stand in for the JSON
        # contract: report the failure as an explicit reason instead.
        incomplete = 'read-error'
    if incomplete is None and escaped:
        incomplete = 'tree-escape'
    if incomplete is not None:
        # A partial accessibility tree must not become a partial target map.
        rows = []
    output = {"rows": rows, "rejections": reasons}
    if incomplete is not None:
        output["incomplete"] = incomplete
    print(json.dumps(output))
    return 0


# ---------------------------------------------------------------------------
# watch mode — WATCH-BUILD-3 (design §4.1–4.2, §8.4)
# ---------------------------------------------------------------------------
#
# Event-driven, no polling. A GLib timeout (default 50 ms) drains the 200 ms
# coalescing debounce; the socket2 reader blocks on its socket in a thread.
# Nothing here is persisted, and a broken stdout pipe ends the child (§8.8).
#
# Rail 1 is enforced in the walk: the role is read before any property, so a
# PASSWORD_TEXT node (or one whose role identifies nothing) becomes a geometry
# tombstone and get_name() is never called. The daemon re-applies the SECRET
# screen to every row (watch_ingest) as defence in depth — this child is system
# python and cannot import the package.
#
# Fail dark: a window that could not be read completely is reported stale, never
# as a partial live tree, and a lost event source stales every window and ends
# the child.

#: Structural AT-SPI events only. Text events are NEVER subscribed: their
#: payload can carry inserted/selected text (rail 1, design §4.2).
WATCH_ATSPI_EVENTS = (
    "window:create",
    "window:destroy",
    "window:activate",
    "object:children-changed:add",
    "object:children-changed:remove",
    "object:state-changed:showing",
    "object:property-change:accessible-name",
    "object:bounds-changed",
)
WATCH_ATSPI_NEVER = (
    "object:text-changed:*",
    "object:text-selection-changed",
)
WATCH_HYPR_EVENTS = (
    "openwindow", "closewindow", "movewindowv2", "windowtitle",
    "workspace", "monitoradded", "monitorremoved",
)

MAX_DELTA_BYTES = 64 * 1024
MAX_NAME_LEN = 64
MAX_NODES_PER_WINDOW = 256
MAX_WALK_VISITED = 1000
MAX_CHILDREN = 150
MAX_WINDOWS = 128
#: Hyprland sends at most 1024 bytes of data per socket2 line.
MAX_HYPR_LINE = 4096
MAX_QUEUED_EVENTS = 1024

COALESCE_S = 0.2
PER_WINDOW_RATE = 50.0
GLOBAL_RATE = 300.0
SUSTAINED_FLOOD_S = 5.0
#: Desktop liveness probe cadence. A bus that dies silently stops events
#: without ever raising here, so the last walked tree would stay `live`
#: while the screen moved on (issue #218).
ATSPI_PROBE_S = 2.0

_SENSITIVE_ROLES = frozenset({"password text"})
_UNKNOWN_ROLES = frozenset({"", "unknown", "invalid", "extended"})
_GEOMETRY_ONLY_ROLES = frozenset(
    {"label", "static", "paragraph", "terminal", "document"}
)

#: Linux prctl option; a core dump must never be able to write names to disk.
_PR_SET_DUMPABLE = 28


class WatchClosed(Exception):
    """stdout is gone (broken pipe). The child must exit (§8.8)."""


class IncompleteTree(Exception):
    """A window could not be read completely; its partial rows are discarded.

    ``reason`` is a fixed code for the stale delta, never content.
    """

    def __init__(self, reason):
        super().__init__(reason)
        self.reason = reason


def _norm_role(role):
    """Canonical role key — same normalisation as watch_ingest."""
    return " ".join(
        str(role or "").casefold().replace("_", " ").replace("-", " ").split()
    )


def _geometry_only(role):
    """D1 roles. AT-SPI also has "document web", "document frame" and so on."""
    return role in _GEOMETRY_ONLY_ROLES or role.startswith("document ")


def _cap(text):
    return str(text or "")[:MAX_NAME_LEN]


def _node_row(parent, role, rect, name, sensitive):
    row = {"parent": parent, "role": role, "rect": [float(v) for v in rect]}
    if sensitive:
        row["sensitive"] = True
    elif name is not None:
        row["name"] = name
    return row


def _rect_within(inner, outer):
    x, y, w, h = inner
    ox, oy, ow, oh = outer
    return ox <= x and oy <= y and x + w <= ox + ow and y + h <= oy + oh


def _classify_role(node, atspi):
    """``(sensitive, role)`` from role APIs alone, before any content getter.

    A real ``Atspi.Role`` is an IntEnum, so ``str()`` of it is "40" and never
    "password text". Identity is compared with the binding's own member and the
    name comes from ``get_role_name()``. A role that identifies nothing counts
    as sensitive: the node could be a password field. Read errors propagate.
    Shared by the one-shot read and the watch walk.
    """
    role = node.get_role()
    if role == atspi.Role.PASSWORD_TEXT:
        return True, "password text"
    vague = [getattr(atspi.Role, member) for member in ("INVALID", "UNKNOWN", "EXTENDED")
             if hasattr(atspi.Role, member)]
    # PyGObject returns a bare int for a value its typelib cannot name.
    if not isinstance(role, type(atspi.Role.PASSWORD_TEXT)) or role in vague:
        return True, "unknown"
    name = node.get_role_name()
    name = _norm_role(name) if isinstance(name, str) else ""
    if name in _SENSITIVE_ROLES:
        return True, "password text"
    if name in _UNKNOWN_ROLES:
        return True, "unknown"
    return False, name


def _descendant_rect(node, window_rect, coord_type):
    """(x, y, w, h) in screen coords, or None when there is no geometry.

    Reads extents only — never name/description/text/value. WINDOW coords are
    translated from the window origin, matching the one-shot helper's rule.
    Read errors propagate: "unreadable" is not the same as "not on screen".
    """
    get_component = getattr(node, "get_component_iface", None)
    target = node
    if callable(get_component):
        target = get_component()
        if target is None:
            return None
    get_extents = getattr(target, "get_extents", None)
    if not callable(get_extents):
        return None
    r = get_extents(coord_type)
    x, y, w, h = float(r.x), float(r.y), float(r.width), float(r.height)
    if w <= 0 or h <= 0 or x == -2147483648 or y == -2147483648:
        return None
    return (window_rect[0] + x, window_rect[1] + y, w, h)


def _walk_window_tree(window_node, window_rect, atspi, *,
                      max_nodes=MAX_NODES_PER_WINDOW):
    """Walk one window into delta rows. Returns ``(rows, escaped)``.

    Role before property: a sensitive node yields a tombstone row, and neither
    its name/description/text/value nor its subtree is requested. D1
    geometry-only roles yield a row with no name key at all. ``escaped`` means a
    descendant fell outside its window, so the caller drops the whole window
    (same rule as the one-shot helper). Raises ``IncompleteTree`` when a cap, a
    failed read or an unplaced unidentified node leaves part of the window unseen.
    """
    if window_node is None:
        raise IncompleteTree("unresolved")
    if window_rect[2] <= 0 or window_rect[3] <= 0:
        raise IncompleteTree("no-geometry")
    showing = atspi.StateType.SHOWING
    defunct = getattr(atspi.StateType, "DEFUNCT", None)
    window_coord = atspi.CoordType.WINDOW
    rows = []
    stack = [(window_node, None)]
    visited = 0
    try:
        while stack:
            node, parent = stack.pop()
            visited += 1
            if node is None:  # AT-SPI returns NULL when a child lookup fails
                raise IncompleteTree("read-error")
            states = node.get_state_set()
            if defunct is not None and states.contains(defunct):
                raise IncompleteTree("read-error")
            if not states.contains(showing):
                continue
            sensitive, role = _classify_role(node, atspi)
            if parent is None:
                rect = (float(window_rect[0]), float(window_rect[1]),
                        float(window_rect[2]), float(window_rect[3]))
            else:
                rect = _descendant_rect(node, window_rect, window_coord)
                if rect is not None and not _rect_within(rect, window_rect):
                    return [], True
            # A node without geometry gets no row, but its children still count.
            below = parent
            if rect is not None:
                if len(rows) >= max_nodes:
                    raise IncompleteTree("node-cap")
                name = None
                if not sensitive and not _geometry_only(role):
                    name = _cap(node.get_name())
                rows.append(_node_row(parent, role, rect, name, sensitive))
                below = len(rows) - 1
            if sensitive:
                # Unidentified, unplaced and with children: nothing covers what
                # is below, so the window cannot be called complete.
                if rect is None and role == "unknown" and node.get_child_count() != 0:
                    raise IncompleteTree("unplaced-node")
                continue
            count = node.get_child_count()
            if count < 0:  # AT-SPI reports a failed read as -1
                raise IncompleteTree("read-error")
            if count > MAX_CHILDREN:
                raise IncompleteTree("child-cap")
            # Never queue more than the visit budget can still cover.
            if visited + len(stack) + count > MAX_WALK_VISITED:
                raise IncompleteTree("visit-cap")
            stack.extend((node.get_child_at_index(index), below)
                         for index in reversed(range(count)))
    except IncompleteTree:
        raise
    except Exception:
        raise IncompleteTree("read-error") from None
    if not rows:  # the window itself is not showing
        raise IncompleteTree("window-hidden")
    return rows, False


def encode_delta(delta):
    """One NDJSON line. ASCII, key-sorted, no whitespace."""
    return json.dumps(delta, separators=(",", ":"), ensure_ascii=True,
                      sort_keys=True)


def _fit_nodes(delta, limit=MAX_DELTA_BYTES):
    """Truncate ``nodes`` until the encoded delta fits. True when truncated.

    A delta over 64 KiB must never reach the pipe (§4.1); a truncated tree is
    marked stale so it is never used for a ring.
    """
    nodes = delta.get("nodes")
    if not nodes or len(encode_delta(delta).encode("utf-8")) <= limit:
        return False
    # Mark before measuring: the marks are part of the line that must fit.
    delta.update(state="stale", truncated=True)
    low, high = 0, len(nodes)
    while low < high:
        mid = (low + high + 1) // 2
        trial = dict(delta, nodes=nodes[:mid])
        if len(encode_delta(trial).encode("utf-8")) <= limit:
            low = mid
        else:
            high = mid - 1
    delta["nodes"] = nodes[:low]
    return True


class FloodGate:
    """§8.4: token buckets, 200 ms coalescing, 5 s sustained → frozen."""

    def __init__(self, *, per_window_rate=PER_WINDOW_RATE,
                 global_rate=GLOBAL_RATE, coalesce_s=COALESCE_S,
                 sustained_s=SUSTAINED_FLOOD_S, now=time.monotonic):
        self.per_window_rate = float(per_window_rate)
        self.global_rate = float(global_rate)
        self.coalesce_s = float(coalesce_s)
        self.sustained_s = float(sustained_s)
        self._now = now
        self._global = [float(global_rate), now()]
        self._window = {}
        self._events = {}
        self._dirty = {}
        self._frozen = set()
        self.dropped = 0
        self.floods = 0

    def _refill(self, bucket, rate, now):
        tokens, stamp = bucket
        elapsed = now - stamp
        if elapsed > 0:
            tokens = min(rate, tokens + elapsed * rate)
            bucket[0], bucket[1] = tokens, now
        return tokens

    def _drop(self, key, now):
        self.dropped += 1

    def observe(self, key, now):
        """Record an event arrival (pre-admission) for the sustained detector.

        The sliding window is what "sustained" means: a short burst that the
        bucket absorbs is not a flood, but a rate above the bucket for a full
        ``sustained_s`` window is.
        """
        stamps = self._events.setdefault(key, [])
        stamps.append(now)
        cutoff = now - self.sustained_s
        if stamps[0] < cutoff:
            stamps[:] = [t for t in stamps if t >= cutoff]

    def admit(self, key, now):
        """Token-bucket admission. False = dropped (counted, never spun)."""
        if key in self._frozen:
            return False
        global_tokens = self._refill(self._global, self.global_rate, now)
        if global_tokens < 1.0:
            self._drop(key, now)
            return False
        bucket = self._window.get(key)
        if bucket is None:
            bucket = [self.per_window_rate, now]
            self._window[key] = bucket
        window_tokens = self._refill(bucket, self.per_window_rate, now)
        if window_tokens < 1.0:
            self._drop(key, now)
            return False
        self._global[0] = global_tokens - 1.0
        bucket[0] = window_tokens - 1.0
        return True

    def note(self, key, now):
        """Anchor the coalescing debounce for a window."""
        self._dirty.setdefault(key, now)

    def due(self, key, now):
        stamp = self._dirty.get(key)
        return stamp is not None and now - stamp >= self.coalesce_s

    def clear_dirty(self, key):
        self._dirty.pop(key, None)

    def is_frozen(self, key):
        return key in self._frozen

    def freeze_if_sustained(self, key, now):
        """True on the tick where a window becomes frozen (flood ≥ 5 s)."""
        if key in self._frozen:
            return False
        stamps = self._events.get(key) or []
        if len(stamps) > self.per_window_rate * self.sustained_s:
            self._frozen.add(key)
            self.floods += 1
            return True
        return False

    def forget(self, key):
        self._window.pop(key, None)
        self._events.pop(key, None)
        self._dirty.pop(key, None)
        self._frozen.discard(key)

    def clear(self):
        self._window.clear()
        self._events.clear()
        self._dirty.clear()
        self._frozen.clear()
        self.dropped = 0
        self.floods = 0


def _window_delta(key, seq, record):
    return {
        "type": "window", "key": key, "seq": seq,
        "pid": int(record.get("pid", 0) or 0),
        "app": _cap(record.get("app", "")),
        "title": _cap(record.get("title", "")),
        "rect": [float(v) for v in (record.get("rect") or (0, 0, 0, 0))],
        "output": str(record.get("output", "") or ""),
        "workspace": int(record.get("workspace", 0) or 0),
        "visible": bool(record.get("visible", False)),
        "focus_rank": int(record.get("focus_rank", 0) or 0),
    }


class WatchSession:
    """Event-driven delta producer. Platform sources are injected.

    The session owns seq assignment, coalescing, flood control and the 64 KiB
    cap. It never touches a bus: callers feed it window/node events and call
    ``tick()`` to drain the debounce. Once a source is lost it stays dark.
    """

    def __init__(self, *, emit, walk=None, snapshot=None, flood=None,
                 now=time.monotonic):
        self._emit = emit
        self.walk = walk
        self._snapshot = snapshot
        self._flood = flood if flood is not None else FloodGate(now=now)
        self._now = now
        self._lock = threading.Lock()
        self._seq = {}
        self._windows = {}
        self._listeners = []
        self._closed = False
        self.lost = None  # reason code once an event source is gone
        self.emitted = 0
        self.truncated = 0
        self.incomplete = 0
        self.walk_errors = 0

    # -- accessors ---------------------------------------------------------
    @property
    def closed(self):
        return self._closed

    def windows(self):
        return dict(self._windows)

    def keys_for_pid(self, pid):
        return [k for k, w in self._windows.items() if w.get("pid") == pid]

    def key_for_pid(self, pid):
        matches = self.keys_for_pid(pid)
        if not matches:
            return None
        return min(matches,
                   key=lambda k: (self._windows[k].get("focus_rank", 0), k))

    def attach(self, listener):
        self._listeners.append(listener)
        listener.bind(self)

    def start(self):
        for listener in self._listeners:
            start = getattr(listener, "start", None)
            if callable(start):
                start()

    # -- emit --------------------------------------------------------------
    def _next_seq(self, key):
        seq = self._seq.get(key, 0) + 1
        self._seq[key] = seq
        return seq

    def _send(self, delta):
        if delta.get("type") == "nodes" and _fit_nodes(delta):
            self.truncated += 1
        line = encode_delta(delta)
        with self._lock:
            if self._closed:
                return False
            try:
                self._emit(line)
            except BrokenPipeError:
                self._closed = True
                raise WatchClosed from None
            except OSError as exc:
                if exc.errno == 32:  # EPIPE
                    self._closed = True
                    raise WatchClosed from None
                raise
        self.emitted += 1
        return True

    def _emit_stale(self, key, now, reason):
        self._send({"type": "stale", "key": key, "seq": self._next_seq(key),
                    "reason": reason})

    def lose_source(self, reason):
        """A source is gone, so no tree can be trusted: stale all, then stop.

        Nothing more is emitted and ``tick()`` returns False, so the child
        exits. Only a fresh child, with a fresh sync, can report live again.
        """
        if self.lost is not None:
            return
        self.lost = reason
        now = self._now()
        for key in list(self._windows):
            self._emit_stale(key, now, reason)

    # -- window events -----------------------------------------------------
    def _lookup(self, key):
        snapshot = self._snapshot
        if snapshot is None:
            return None
        try:
            records = snapshot() or {}
        except Exception:
            return None
        return records.get(key)

    def _record(self, key, raw):
        try:
            record = {
                "pid": int(raw.get("pid", 0) or 0),
                "app": _cap(raw.get("app", "")),
                "title": _cap(raw.get("title", "")),
                "rect": [float(v) for v in (raw.get("rect") or (0, 0, 0, 0))],
                "output": str(raw.get("output", "") or ""),
                "workspace": int(raw.get("workspace", 0) or 0),
                "visible": bool(raw.get("visible", False)),
                "focus_rank": int(raw.get("focus_rank", 0) or 0),
            }
        except (AttributeError, TypeError, ValueError):
            return None
        self._windows[key] = record
        return record

    def _darken(self, key, reason):
        """What we knew about this window is out of date.

        Stale it and drop its geometry, so that no re-walk can report it live
        until a fresh record arrives.
        """
        record = self._windows.get(key)
        if record is None:
            return
        record["rect"] = [0.0, 0.0, 0.0, 0.0]
        self._emit_stale(key, self._now(), reason)

    def on_window_event(self, event):
        if self._closed or self.lost is not None:
            return
        key = str(event.get("key", "") or "")
        if not key:
            return
        if event.get("kind") == "close":
            self._windows.pop(key, None)
            self._flood.forget(key)
            self._send({"type": "close", "key": key,
                        "seq": self._next_seq(key)})
            return
        if "rect" not in event:
            found = self._lookup(key)
            if found is not None:
                event = {**found, **event}
        record = self._record(key, event)
        if record is None:
            self._darken(key, "window-changed")
            return
        now = self._now()
        seq = self._next_seq(key)
        # The window may have moved, so re-walk it. Noted even when this delta
        # is dropped below: the re-walk then exposes the seq gap.
        self._flood.note(key, now)
        if not self._flood.admit(key, now):
            return
        self._send(_window_delta(key, seq, record))

    def on_hypr_event(self, name, detail):
        """Hyprland socket2 event (§4.2). Identity only, never content."""
        if self._closed or self.lost is not None or name not in WATCH_HYPR_EVENTS:
            return
        if name in ("workspace", "monitoradded", "monitorremoved"):
            # These move or re-home many windows at once.
            if self._snapshot is None:
                for key in list(self._windows):
                    self._darken(key, "window-changed")
            else:
                self.sync()
            return
        key, comma, rest = detail.partition(",")
        key = key.strip()
        if not key:  # which window changed is unknown
            self.lose_source("bad-event")
            return
        if name == "closewindow":
            self.on_window_event({"kind": "close", "key": key})
            return
        record = self._lookup(key)
        if name == "openwindow" and record is None:
            # socket2 sends "address,workspace,class,title": no pid, geometry
            # or output, so without a snapshot the window stays dark.
            fields = rest.split(",", 2)
            if len(fields) < 3:
                return
            workspace, app, title = fields
            record = {"workspace": int(workspace) if workspace.isdecimal() else 0,
                      "app": app, "title": title}
        elif name == "windowtitle" and comma:
            record = {**(record or {}), "title": rest}
        if record is None:  # moved or retitled, and the new state is unknown
            self._darken(key, "window-changed")
            return
        self.on_window_event({"kind": "window", "key": key, **record})

    # -- node events -------------------------------------------------------
    def on_node_event(self, event):
        if self._closed or self.lost is not None:
            return
        key = str(event.get("key", "") or "")
        if not key or key not in self._windows:
            return
        now = self._now()
        if self._flood.is_frozen(key):
            return
        self._flood.observe(key, now)
        if not self._flood.admit(key, now):
            return
        self._flood.note(key, now)

    # -- tick / sync -------------------------------------------------------
    def tick(self):
        """Drain queued source events and the debounce. False = child must stop."""
        if self._closed or self.lost is not None:
            return False
        for listener in self._listeners:
            drain = getattr(listener, "drain", None)
            if callable(drain):
                drain()
        if self._closed or self.lost is not None:
            return False
        now = self._now()
        for key in list(self._windows):
            if self._closed:
                return False
            if self._flood.is_frozen(key):
                continue
            if self._flood.freeze_if_sustained(key, now):
                self._emit_stale(key, now, "flood")
                continue
            if self._flood.due(key, now):
                self._flood.clear_dirty(key)
                self._rewalk(key, now)
        return not self._closed

    def _rewalk(self, key, now):
        walk = self.walk
        if walk is None:
            return
        try:
            rows, escaped = walk(key)
        except IncompleteTree as exc:
            self.incomplete += 1
            self._emit_stale(key, now, exc.reason)
            return
        except Exception:
            self.walk_errors += 1
            self._emit_stale(key, now, "walk-error")
            return
        if escaped:
            self._emit_stale(key, now, "tree-escape")
            return
        self._send({"type": "nodes", "key": key, "seq": self._next_seq(key),
                    "state": "live", "nodes": list(rows or [])})

    def sync(self):
        """Full resync (ARMING, §4.6): identity deltas, then mark all dirty."""
        if self._closed or self.lost is not None:
            return
        snapshot = self._snapshot
        if snapshot is None:
            return
        try:
            records = {str(k): v for k, v in (snapshot() or {}).items()}
        except Exception:
            for key in list(self._windows):
                self._darken(key, "sync-error")
            return
        for key in list(self._windows):
            if key not in records:  # its close event was missed
                self.on_window_event({"kind": "close", "key": key})
        now = self._now()
        for key in list(records)[:MAX_WINDOWS]:
            record = self._record(key, records[key])
            if record is None:
                self._darken(key, "sync-error")
                continue
            self._send(_window_delta(key, self._next_seq(key), record))
            self._flood.note(key, now)


def _default_atspi_register(atspi, event_type, callback):
    """Subscribe one ``Atspi.EventListener`` (design §4.2).

    libatspi has no ``Registry`` class. The caller must keep the returned
    listener, or the subscription goes with it.
    """
    listener = atspi.EventListener.new(callback)
    if not listener.register(event_type):
        raise RuntimeError("event registration refused")
    return listener


class AtspiSource:
    """AT-SPI structural event listener. Never text events (rail 1)."""

    def __init__(self, atspi, session, *, register=None):
        self._atspi = atspi
        self._session = session
        self._register = register
        self._desktop = None
        self._subscriptions = []
        self._failed = False
        self._last_probe = None

    def bind(self, session):
        self._session = session
        session.walk = self.walk

    def start(self):
        """Subscribe to structural events. Any failure means no source: dark."""
        atspi = self._atspi
        register = self._register or _default_atspi_register
        try:
            if atspi.init() == 2:  # 0 ok, 1 already initialised, 2 no bus
                raise RuntimeError("no accessibility bus")
            self._desktop = atspi.get_desktop(0)
            self._subscriptions = [register(atspi, event_type, self._on_event)
                               for event_type in WATCH_ATSPI_EVENTS]
        except Exception:
            self._subscriptions = []
            self._session.lose_source("atspi-error")

    def _on_event(self, event, *_user_data):
        # A GI callback: PyGObject would print an escaping exception, message
        # and all, so nothing leaves this frame.
        try:
            pid = self._pid_of(getattr(event, "source", None))
            if pid is None:
                return
            # Which of the app's windows changed is unknown: refresh them all.
            for key in self._session.keys_for_pid(pid):
                self._session.on_node_event({"kind": "node", "key": key})
        except Exception:
            self._failed = True  # reported by drain(), on the tick

    def drain(self):
        if self._failed:
            self._session.lose_source("atspi-error")
            return
        # A bus that dies silently stops events but not this tick: without a
        # probe, the last walked tree would stay `live` for ever while the
        # screen moved on. Probe the desktop on a slow cadence; anything
        # unreadable loses the source (issue #218 fail-dark disconnects).
        now = self._session._now()
        if self._last_probe is None or now - self._last_probe >= ATSPI_PROBE_S:
            self._last_probe = now
            try:
                # A desktop that was available and then vanishes may
                # indicate a dead bus; a previously live tree must go dark.
                desktop = self._atspi.get_desktop(0)
                if desktop is None:
                    if self._desktop is not None:
                        raise RuntimeError("desktop disappeared")
                elif desktop.get_child_count() < 0:
                    raise RuntimeError("unreadable desktop")
                else:
                    self._desktop = desktop
            except Exception:
                self._session.lose_source("atspi-error")

    def resolve(self, source):
        """Map an AT-SPI event source to a tracked window key."""
        pid = self._pid_of(source)
        return None if pid is None else self._session.key_for_pid(pid)

    def _pid_of(self, source):
        """The pid behind an event source, walking up to its app if need be.

        Reads the pid only — never a property of the source's own content.
        """
        node = source
        for _ in range(64):
            if node is None:
                return None
            if callable(getattr(node, "get_process_id", None)):
                try:
                    return node.get_process_id()
                except Exception:
                    return None
            node = self._parent_of(node)
        return None

    @staticmethod
    def _parent_of(node):
        get_parent = getattr(node, "get_parent", None)
        if not callable(get_parent):
            return None
        try:
            return get_parent()
        except Exception:
            return None

    def _find_window(self, desktop, record):
        """The one showing window this record names, or None.

        The pid must match, and so must the title when there is one. Two
        candidates, or an app that cannot be read, is ambiguous: no guess.
        """
        pid = record.get("pid")
        title = record.get("title", "")
        if not pid:
            return None
        matches = []
        try:
            showing = self._atspi.StateType.SHOWING
            for i in range(desktop.get_child_count()):
                app = desktop.get_child_at_index(i)
                try:
                    if app.get_process_id() != pid:
                        continue
                except Exception:  # noqa: S112 - an unreadable app is not this one
                    continue
                for j in range(app.get_child_count()):
                    window = app.get_child_at_index(j)
                    if not window.get_state_set().contains(showing):
                        continue
                    # Role before property here too (rail 1).
                    if title and (_classify_role(window, self._atspi)[0]
                                  or _cap(window.get_name()) != title):
                        continue
                    matches.append(window)
        except Exception:
            return None
        return matches[0] if len(matches) == 1 else None

    def walk(self, key):
        """Resolve the window afresh and walk it. Anything ambiguous is dark."""
        record = self._session.windows().get(key)
        if record is None or self._desktop is None:
            raise IncompleteTree("unresolved")
        window = self._find_window(self._desktop, record)
        return _walk_window_tree(window, record["rect"], self._atspi)


class HyprlandSource:
    """socket2 window-lifecycle reader (§4.2). Blocks in a thread, no polling.

    Input is bounded: an over-long line, a line that is not ``EVENT>>DATA``, a
    full queue or the end of the stream loses the source.
    """

    def __init__(self, path, session):
        self._path = path
        self._session = session
        self._queue = queue.Queue(maxsize=MAX_QUEUED_EVENTS)
        self._overflowed = False
        self._stop = threading.Event()
        self._thread = None

    def bind(self, session):
        self._session = session

    def start(self):
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()

    def _offer(self, name, detail=""):
        """Queue for the tick. False once the bound is hit: events are lost."""
        try:
            self._queue.put_nowait((name, detail))
        except queue.Full:
            self._overflowed = True
            return False
        return True

    def _run(self):
        try:
            sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            sock.connect(self._path)
            sock.settimeout(0.5)
        except Exception:
            self._offer("socket-error")
            return
        buffer = b""
        failure = "socket-eof"
        while not (self._stop.is_set() or self._overflowed):
            try:
                chunk = sock.recv(4096)
            except TimeoutError:
                continue
            except Exception:
                failure = "socket-error"
                break
            if not chunk:
                break
            *lines, buffer = (buffer + chunk).split(b"\n")
            if len(buffer) > MAX_HYPR_LINE or any(
                    len(line) > MAX_HYPR_LINE or b">>" not in line for line in lines):
                failure = "bad-event"
                break
            for line in lines:
                name, _, detail = line.decode("utf-8", "replace").partition(">>")
                if not self._offer(name.strip(), detail):
                    break
        try:
            sock.close()
        except Exception:  # noqa: S110 - closing a dead socket changes nothing
            pass
        self._offer(failure)

    def drain(self):
        """Feed queued socket2 events to the session (called from tick).

        Workspace/monitor events coalesce to ONE resync per drain: a full
        queue of them used to amplify into a full sync per event (1024 syncs
        × every window ≈ 21 MB in a single tick), which is exactly the
        bounded-buffering gap the review left open (issue #218).
        """
        if self._overflowed:
            self._session.lose_source("event-overflow")
            return
        resync = False
        # At most one queue's worth per tick, so a fast sender cannot hold it.
        for _ in range(MAX_QUEUED_EVENTS):
            try:
                name, detail = self._queue.get_nowait()
            except queue.Empty:
                break
            if name in ("socket-error", "socket-eof", "bad-event"):
                self._session.lose_source(name)
                return
            if name in ("workspace", "monitoradded", "monitorremoved"):
                # These move or re-home many windows at once; one sync at the
                # end of the drain covers every queued occurrence of them.
                resync = True
                continue
            self._session.on_hypr_event(name, detail)
        if resync and not (self._session.closed or self._session.lost is not None):
            self._session.on_hypr_event("workspace", "")


def _import_atspi():
    import gi
    gi.require_version('Atspi', '2.0')
    from gi.repository import Atspi
    return Atspi


def _hypr_socket_path():
    runtime = os.environ.get("XDG_RUNTIME_DIR", "")
    instance = os.environ.get("HYPRLAND_INSTANCE_SIGNATURE", "")
    if not runtime or not instance:
        return None
    return os.path.join(runtime, "hypr", instance, ".socket2.sock")


def build_watch_session(*, emit, atspi=None, socket_path=None, snapshot=None,
                        now=time.monotonic):
    """Wire the session to the real sources (or injected fakes in tests)."""
    session = WatchSession(emit=emit, snapshot=snapshot, now=now)
    if atspi is None:
        atspi = _import_atspi()
    session.attach(AtspiSource(atspi, session))
    path = socket_path if socket_path is not None else _hypr_socket_path()
    if path:
        session.attach(HyprlandSource(path, session))
    return session


class _GLibLoop:
    """GLib main loop adapter: ``run(tick, tick_ms)`` + ``quit()``."""

    def __init__(self):
        from gi.repository import GLib
        self._glib = GLib
        self._loop = GLib.MainLoop()

    def run(self, tick, tick_ms):
        loop = self._loop
        failure = []

        def cb():
            try:
                if tick():
                    return True
            except BaseException as exc:  # re-raised below
                # PyGObject would print it, drop this timer and leave the loop
                # running: a child that never ticks again.
                failure.append(exc)
            loop.quit()
            return False

        self._glib.timeout_add(tick_ms, cb)
        loop.run()
        if failure:
            raise failure[0]

    def quit(self):
        self._loop.quit()


def _harden():
    """RLIMIT_CORE=0 + PR_SET_DUMPABLE=0 (§8.7).

    A core dump must never be able to write node names to disk. Refusal is
    not fatal: the child keeps watching and the daemon journals the gap.
    """
    try:
        import resource
        resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
    except Exception:  # noqa: S110 - refusal is journalled by the daemon (D3)
        pass
    try:
        import ctypes
        ctypes.CDLL(None, use_errno=True).prctl(_PR_SET_DUMPABLE, 0, 0, 0, 0)
    except Exception:  # noqa: S110 - refusal is journalled by the daemon (D3)
        pass


def _stderr_line(stream, text):
    """Metadata-only diagnostics. Never an exception message or node repr."""
    try:
        stream.write(f"watch.child {text}\n")
        stream.flush()
    except Exception:  # noqa: S110 - a broken stderr must not mask the exit code
        pass


def _silence_stdout(stream):
    """Point stdout at devnull after a broken pipe (§8.8)."""
    try:
        fd = stream.fileno()
    except Exception:
        return
    try:
        null = os.open(os.devnull, os.O_WRONLY)
    except Exception:
        return
    try:
        os.dup2(null, fd)
    except Exception:  # noqa: S110 - the pipe is already gone
        pass
    finally:
        try:
            os.close(null)
        except Exception:  # noqa: S110 - closing a dead fd changes nothing
            pass


def watch(*, emit=None, atspi=None, socket_path=None, snapshot=None,
          loop=None, tick_ms=50, stdout=None, stderr=None,
          now=time.monotonic):
    """Run the watcher child. Returns a process exit code.

    Everything platform-specific is injected so tests drive the session with
    fake event sources; the defaults are the real GI/socket2 wiring.
    """
    out = stdout if stdout is not None else sys.stdout
    err = stderr if stderr is not None else sys.stderr
    _harden()
    try:
        def sink(line):
            out.write(line + "\n")
            out.flush()

        session = build_watch_session(
            emit=emit if emit is not None else sink, atspi=atspi,
            socket_path=socket_path, snapshot=snapshot, now=now)
        session.start()  # subscribe first, so no change falls between the two
        session.sync()
        active = loop if loop is not None else _GLibLoop()
        active.run(session.tick, tick_ms)
        if session.lost is not None:
            _stderr_line(err, "lost=" + session.lost)
            return 1
        return 0
    except WatchClosed:
        return 0
    except Exception as exc:
        _stderr_line(err, "error=" + type(exc).__name__)
        return 1
    finally:
        _silence_stdout(out)


if __name__ == '__main__':
    _mode = sys.argv[1] if len(sys.argv) > 1 else ''
    if _mode == 'portal':
        sys.exit(portal())
    if _mode == 'watch':
        sys.exit(watch())
    sys.exit(atspi())
