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
    for i in range(desktop.get_child_count()):
        app = desktop.get_child_at_index(i)
        if app.get_process_id() != pid:
            continue
        for j in range(app.get_child_count()):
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

    rows = []
    if len(candidates) > 1:
        reasons['ambiguous'] = len(candidates)
    elif not candidates and not reasons:
        reasons['no_pid_windows'] = 1
    if len(candidates) == 1:
        window, screen_rect, dx, dy = candidates[0]
        screen_x, screen_y, window_width, window_height = screen_rect
        window_rect = (screen_x + dx, screen_y + dy, window_width, window_height)
        window_x, window_y = window_rect[:2]
        escaped = False
        stack = [(window, True)]
        visited = 0
        while stack and visited < 1000:
            node, is_window = stack.pop()
            visited += 1
            if node is None:
                continue
            states = node.get_state_set()
            if not states.contains(Atspi.StateType.SHOWING):
                continue
            sensitive = node.get_role() == Atspi.Role.PASSWORD_TEXT
            # Decide sensitivity before requesting any accessible content. Keep
            # only a geometry tombstone, with a canonical role (not node text).
            role = 'password text' if sensitive else node.get_role_name()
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
                    if rect is not None and len(rows) < 150:
                        rows.append(['' if sensitive else node.get_name()[:256],
                                     role, rect, sensitive])
            if sensitive:
                # Do not expose content through descendants of a password node.
                continue
            stack.extend((node.get_child_at_index(k), False)
                         for k in reversed(range(min(150, node.get_child_count()))))
        if escaped:
            # A partial accessibility tree must not become a partial target map.
            rows.clear()
    print(json.dumps({"rows": rows, "rejections": reasons}))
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
# PASSWORD_TEXT node becomes a geometry tombstone and get_name() is never
# called. The daemon re-applies the SECRET screen to every row (watch_ingest)
# as defence in depth — this child is system python and cannot import the
# package.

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

COALESCE_S = 0.2
PER_WINDOW_RATE = 50.0
GLOBAL_RATE = 300.0
SUSTAINED_FLOOD_S = 5.0

_SENSITIVE_ROLES = frozenset({"password text"})
_GEOMETRY_ONLY_ROLES = frozenset(
    {"label", "static", "paragraph", "terminal", "document"}
)

#: Linux prctl option; a core dump must never be able to write names to disk.
_PR_SET_DUMPABLE = 28


class WatchClosed(Exception):
    """stdout is gone (broken pipe). The child must exit (§8.8)."""


def _norm_role(role):
    """Canonical role key — same normalisation as watch_ingest."""
    return " ".join(
        str(role or "").casefold().replace("_", " ").replace("-", " ").split()
    )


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


def _descendant_rect(node, window_rect, coord_type):
    """(x, y, w, h) in screen coords for a descendant, or None.

    Reads extents only — never name/description/text/value. WINDOW coords are
    translated from the window origin, matching the one-shot helper's rule.
    """
    get_component = getattr(node, "get_component_iface", None)
    target = None
    if callable(get_component):
        try:
            target = get_component()
        except Exception:
            return None
        if target is None:
            return None
    else:
        target = node
    get_extents = getattr(target, "get_extents", None)
    if not callable(get_extents):
        return None
    try:
        r = get_extents(coord_type)
        x, y, w, h = float(r.x), float(r.y), float(r.width), float(r.height)
    except Exception:
        return None
    if w <= 0 or h <= 0 or x == -2147483648 or y == -2147483648:
        return None
    return (window_rect[0] + x, window_rect[1] + y, w, h)


def _walk_window_tree(window_node, window_rect, atspi, *,
                      max_nodes=MAX_NODES_PER_WINDOW):
    """Walk one window into delta rows. Returns ``(rows, escaped)``.

    Role before property: a PASSWORD_TEXT node yields a tombstone row and its
    name/description/text/value are never requested. D1 geometry-only roles
    yield a row with no name key at all. ``escaped`` means a descendant fell
    outside its window — a partial tree must not become a partial target map,
    so the caller drops the whole window (same rule as the one-shot helper).
    """
    rows = []
    if window_rect[2] <= 0 or window_rect[3] <= 0:
        return [], False
    showing = atspi.StateType.SHOWING
    window_coord = atspi.CoordType.WINDOW
    stack = [(window_node, None)]
    visited = 0
    while stack and visited < MAX_WALK_VISITED and len(rows) < max_nodes:
        node, parent = stack.pop()
        visited += 1
        if node is None:
            continue
        try:
            states = node.get_state_set()
            role = _norm_role(node.get_role())
        except Exception:  # noqa: S112 - a dead node must not kill the walk
            continue
        if not states.contains(showing):
            continue
        sensitive = role in _SENSITIVE_ROLES
        if parent is None:
            rect = (float(window_rect[0]), float(window_rect[1]),
                    float(window_rect[2]), float(window_rect[3]))
        else:
            rect = _descendant_rect(node, window_rect, window_coord)
            if rect is None:
                continue
            if not _rect_within(rect, window_rect):
                return [], True
        name = None
        if not sensitive and role not in _GEOMETRY_ONLY_ROLES:
            try:
                name = _cap(node.get_name())
            except Exception:
                name = ""
        rows.append(_node_row(parent, role, rect, name, sensitive))
        if sensitive:
            continue
        try:
            count = node.get_child_count()
        except Exception:  # noqa: S112 - no children readable means no children
            continue
        children = []
        for index in reversed(range(min(MAX_CHILDREN, count))):
            try:
                children.append((node.get_child_at_index(index), len(rows) - 1))
            except Exception:  # noqa: S112 - a dead child slot is skipped
                continue
        stack.extend(children)
    return rows, False


def encode_delta(delta):
    """One NDJSON line. ASCII, key-sorted, no whitespace."""
    return json.dumps(delta, separators=(",", ":"), ensure_ascii=True,
                      sort_keys=True)


def _fit_nodes(delta, limit=MAX_DELTA_BYTES):
    """Truncate ``nodes`` until the encoded delta fits. True when truncated.

    A delta over 64 KiB must never reach the pipe (§4.1); a truncated tree is
    marked stale by the caller so it is never used for a ring.
    """
    nodes = delta.get("nodes")
    if not nodes or len(encode_delta(delta).encode("utf-8")) <= limit:
        return False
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
    ``tick()`` to drain the debounce.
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
        self.emitted = 0
        self.truncated = 0
        self.walk_errors = 0

    # -- accessors ---------------------------------------------------------
    @property
    def closed(self):
        return self._closed

    def windows(self):
        return dict(self._windows)

    def key_for_pid(self, pid):
        matches = [k for k, w in self._windows.items() if w.get("pid") == pid]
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
            delta["truncated"] = True
            delta["state"] = "stale"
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
        except (TypeError, ValueError):
            return None
        self._windows[key] = record
        return record

    def on_window_event(self, event):
        if self._closed:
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
            return
        seq = self._next_seq(key)
        if not self._flood.admit(key, self._now()):
            return
        self._send(_window_delta(key, seq, record))

    def on_hypr_event(self, name, detail):
        """Hyprland socket2 event (§4.2). Identity only, never content."""
        if self._closed or name not in WATCH_HYPR_EVENTS:
            return
        if name == "closewindow":
            key = detail.split(",")[0].strip()
            if key:
                self.on_window_event({"kind": "close", "key": key})
            return
        if name == "openwindow":
            parts = detail.split(",", 5)
            key = parts[0].strip()
            if not key:
                return
            record = self._lookup(key)
            if record is not None:
                self.on_window_event({"kind": "window", "key": key, **record})
                return
            self.on_window_event({
                "kind": "window", "key": key,
                "pid": int(parts[1]) if len(parts) > 1 and parts[1].isdigit() else 0,
                "workspace": int(parts[2]) if len(parts) > 2 and parts[2].isdigit() else 0,
                "output": parts[3] if len(parts) > 3 else "",
                "app": parts[4] if len(parts) > 4 else "",
                "title": parts[5] if len(parts) > 5 else "",
            })
            return
        if name == "windowtitle":
            key, _, title = detail.partition(",")
            key = key.strip()
            if key:
                record = self._lookup(key) or {}
                self.on_window_event({"kind": "window", "key": key,
                                      **record, "title": title})
            return
        if name == "movewindowv2":
            key = detail.split(",")[0].strip()
            if key:
                record = self._lookup(key)
                if record is not None:
                    self.on_window_event({"kind": "window", "key": key, **record})
            return
        # workspace / monitor changes move or re-home many windows at once.
        self.sync()

    # -- node events -------------------------------------------------------
    def on_node_event(self, event):
        if self._closed:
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
        """Drain queued source events and the debounce. False when closed."""
        if self._closed:
            return False
        for listener in self._listeners:
            drain = getattr(listener, "drain", None)
            if callable(drain):
                drain()
        if self._closed:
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
        if self._closed:
            return
        snapshot = self._snapshot
        if snapshot is None:
            return
        try:
            records = snapshot() or {}
        except Exception:
            return
        now = self._now()
        for key in list(records)[:MAX_WINDOWS]:
            key = str(key)
            record = self._record(key, records[key])
            if record is None:
                continue
            self._send(_window_delta(key, self._next_seq(key), record))
            self._flood.note(key, now)
        for listener in self._listeners:
            on_sync = getattr(listener, "on_sync", None)
            if callable(on_sync):
                on_sync()


def _default_atspi_register(atspi, event_type, callback):
    """pyatspi2 registration (design §4.2).

    The binding shape is version-dependent; the event-type list is the
    contract and is asserted by tests. Any failure fails dark: no listener,
    no deltas, no indicator.
    """
    registry = atspi.Registry()
    listener = None
    new = getattr(getattr(atspi, "EventListener", None), "new", None)
    if callable(new):
        try:
            listener = new(callback)
        except Exception:
            listener = None
    if listener is None:
        class _Listener:
            def __init__(self, cb):
                self._cb = cb

            def handle_event(self, event):
                self._cb(event)

        listener = _Listener(callback)
    registry.register_event(listener, event_type)
    return registry


class AtspiSource:
    """AT-SPI structural event listener. Never text events (rail 1)."""

    def __init__(self, atspi, session, *, register=None):
        self._atspi = atspi
        self._session = session
        self._register = register
        self._desktop = None
        self._nodes = {}
        self._registry = None

    def bind(self, session):
        self._session = session
        session.walk = self.walk

    def start(self):
        atspi = self._atspi
        try:
            atspi.init()
        except Exception:  # noqa: S110 - already-initialised is not an error
            pass
        try:
            self._desktop = atspi.get_desktop(0)
        except Exception:
            self._desktop = None
        register = self._register or _default_atspi_register
        for event_type in WATCH_ATSPI_EVENTS:
            try:
                self._registry = register(atspi, event_type, self._on_event)
            except Exception:
                self._registry = None
                return  # fail dark

    def _on_event(self, event):
        try:
            source = getattr(event, "source", None)
            if source is None:
                source = getattr(event, "detail1", None)
            key = self.resolve(source)
        except Exception:
            key = None
        if key is not None:
            self._session.on_node_event({"kind": "node", "key": key})

    def resolve(self, source):
        """Map an AT-SPI event source to a tracked window key.

        Walks to the app ancestor and reads its pid only — never a property of
        the event source's own content.
        """
        if source is None:
            return None
        node = source
        app = None
        for _ in range(64):
            if callable(getattr(node, "get_process_id", None)):
                app = node
                break
            parent = self._parent_of(node)
            if parent is None:
                break
            node = parent
        if app is None:
            return None
        try:
            pid = app.get_process_id()
        except Exception:
            return None
        return self._session.key_for_pid(pid)

    @staticmethod
    def _parent_of(node):
        get_parent = getattr(node, "get_parent", None)
        if not callable(get_parent):
            return None
        try:
            return get_parent()
        except Exception:
            return None

    def node_for(self, key):
        return self._nodes.get(key)

    def on_sync(self):
        desktop = self._desktop
        if desktop is None:
            return
        for key, record in self._session.windows().items():
            node = self._find_window(desktop, record)
            if node is not None:
                self._nodes[key] = node

    def _find_window(self, desktop, record):
        pid = record.get("pid")
        title = record.get("title", "")
        try:
            apps = [desktop.get_child_at_index(i)
                    for i in range(desktop.get_child_count())]
        except Exception:
            return None
        for app in apps:
            try:
                if app.get_process_id() != pid:
                    continue
            except Exception:  # noqa: S112 - an unreadable app is not a match
                continue
            try:
                windows = [app.get_child_at_index(j)
                           for j in range(app.get_child_count())]
            except Exception:  # noqa: S112 - an unreadable app has no windows
                continue
            fallback = None
            for window in windows:
                try:
                    if not window.get_state_set().contains(
                            self._atspi.StateType.SHOWING):
                        continue
                except Exception:  # noqa: S112 - an unreadable window is skipped
                    continue
                if fallback is None:
                    fallback = window
                if title:
                    try:
                        if _cap(window.get_name()) == title:
                            return window
                    except Exception:  # noqa: S112 - an unreadable title is no match
                        continue
            return fallback
        return None

    def walk(self, key):
        node = self._nodes.get(key)
        record = self._session.windows().get(key)
        if node is None or record is None:
            return [], False
        return _walk_window_tree(node, record["rect"], self._atspi)


class HyprlandSource:
    """socket2 window-lifecycle reader (§4.2). Blocks in a thread, no polling."""

    def __init__(self, path, session):
        self._path = path
        self._session = session
        self._queue = queue.Queue()
        self._stop = threading.Event()
        self._thread = None

    def bind(self, session):
        self._session = session

    def start(self):
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()

    def _run(self):
        try:
            sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            sock.connect(self._path)
            sock.settimeout(0.5)
        except Exception:
            self._queue.put(("socket-error", ""))
            return
        buffer = b""
        while not self._stop.is_set():
            try:
                chunk = sock.recv(4096)
            except TimeoutError:
                continue
            except Exception:
                break
            if not chunk:
                break
            buffer += chunk
            while b"\n" in buffer:
                line, buffer = buffer.split(b"\n", 1)
                name, _, detail = line.decode("utf-8", "replace").partition(">>")
                self._queue.put((name.strip(), detail))
        try:
            sock.close()
        except Exception:  # noqa: S110 - closing a dead socket changes nothing
            pass
        self._queue.put(("socket-eof", ""))

    def drain(self):
        """Feed queued socket2 events to the session (called from tick)."""
        while True:
            try:
                name, detail = self._queue.get_nowait()
            except queue.Empty:
                return
            if name in ("socket-error", "socket-eof"):
                continue
            self._session.on_hypr_event(name, detail)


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
        glib = self._glib
        loop = self._loop

        def cb():
            if tick():
                return True
            loop.quit()
            return False

        glib.timeout_add(tick_ms, cb)
        loop.run()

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
        session.sync()
        session.start()
        active = loop if loop is not None else _GLibLoop()
        active.run(session.tick, tick_ms)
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
