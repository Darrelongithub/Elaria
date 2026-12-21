"""Native-messaging host relay (local prototype, issue #223 Phase 2).

Topology: Chrome launches this process as the native host
(`com.elaria.arena_link`); its stdio is the framed extension channel.
The Elaria daemon connects over a per-user Unix socket and issues the
same framed ops; the host relays each op to the extension service
worker over the native port and returns its reply. This process never
touches the page itself — all browser effects happen in the extension
worker via `chrome.scripting` into the designated tab.

When Chrome closes the native port (browser exit, extension reload),
this process exits so Chrome can relaunch it on demand.

Daemon-requested ops are forwarded verbatim (op names match the
service worker): probe, read, send, register, stop, status, tabOrigin.
Extension-originated events (e.g. popup designation/stop) are queued and
fetched by the daemon with the host-local `pollEvents` op. Stdout is
reserved for protocol frames; diagnostics go to stderr only, and no
message content is ever logged.

Socket hardening (PR #228 review): the daemon socket lives in a private
per-user directory (mode 0700, owned by the euid; no /tmp fallback).
Binding refuses a pre-existing non-socket path or a live socket, and
only ever unlinks a stale socket that is provably ours (same inode we
created). The socket is created under umask 077, chmod 0600 is verified
(failure is fatal, never ignored), and every accepted peer's uid
(SO_PEERCRED) must match our euid.
"""

from __future__ import annotations

import os
import socket
import stat
import struct
import sys
import threading

from .contract import AckLost, HostError, PreDispatchRefused
from .framing import read_frame, write_frame

DEFAULT_REQUEST_TIMEOUT_SECONDS = 30.0
_SO_PEERCRED = 17  # Linux SO_PEERCRED


class _Pending:
    def __init__(self) -> None:
        self.event = threading.Event()
        self.reply: dict | None = None
        self.error: str | None = None


class ExtensionPortClient:
    """Request/response client for the extension service worker port."""

    def __init__(self, reader, writer, *, request_timeout: float = DEFAULT_REQUEST_TIMEOUT_SECONDS) -> None:
        self._reader = reader
        self._writer = writer
        self._request_timeout = float(request_timeout)
        self._lock = threading.Lock()
        self._write_lock = threading.Lock()
        self._next_id = 1
        self._pending: dict[int, _Pending] = {}
        self._events: list[dict] = []
        self._closed = threading.Event()
        self._reader_thread = threading.Thread(
            target=self._read_loop, name="elaria-extension-reader", daemon=True
        )

    def start(self) -> None:
        self._reader_thread.start()

    def wait_closed(self) -> None:
        """Block until the extension port reaches EOF/error."""
        self._closed.wait()

    def _read_loop(self) -> None:
        try:
            while True:
                message = read_frame(self._reader)
                if message is None:
                    break
                if "id" in message and message.get("id") in self._pending:
                    with self._lock:
                        pending = self._pending.pop(message["id"], None)
                    if pending is not None:
                        pending.reply = message
                        pending.event.set()
                elif message.get("type") == "event":
                    with self._lock:
                        self._events.append(message)
        except (OSError, ValueError):
            pass
        with self._lock:
            stranded = list(self._pending.values())
            self._pending.clear()
        for pending in stranded:
            pending.error = "extension_down"
            pending.event.set()
        self._closed.set()

    def request(self, message: dict) -> dict:
        if self._closed.is_set():
            raise HostError("extension_down")
        with self._lock:
            request_id = self._next_id
            self._next_id += 1
            pending = _Pending()
            self._pending[request_id] = pending
        outgoing = dict(message)
        outgoing["id"] = request_id
        try:
            with self._write_lock:
                write_frame(self._writer, outgoing)
        except (OSError, ValueError) as exc:
            with self._lock:
                self._pending.pop(request_id, None)
            raise HostError("extension_down") from exc
        if not pending.event.wait(self._request_timeout):
            with self._lock:
                self._pending.pop(request_id, None)
            raise HostError("host_timeout")
        if pending.error is not None:
            raise HostError(pending.error)
        reply = pending.reply or {}
        if not reply.get("ok", False):
            error = str(reply.get("error") or "extension_error")
            if reply.get("preDispatch") is True:
                raise PreDispatchRefused(error)
            if error == "ack_lost":
                raise AckLost(error)
            raise HostError(error)
        return reply.get("result") or {}

    def drain_events(self) -> list[dict]:
        with self._lock:
            events = self._events
            self._events = []
            return events


def _validate_socket_parent(socket_path: str) -> None:
    parent = os.path.dirname(os.path.abspath(socket_path))
    try:
        info = os.stat(parent)
    except OSError as exc:
        raise RuntimeError(f"socket parent does not exist: {parent}") from exc
    if not stat.S_ISDIR(info.st_mode):
        raise RuntimeError(f"socket parent is not a directory: {parent}")
    if info.st_uid != os.geteuid():
        raise RuntimeError(f"socket parent not owned by euid: {parent}")
    if stat.S_IMODE(info.st_mode) & 0o077:
        raise RuntimeError(f"socket parent must be private (mode 0700): {parent}")


def _clear_stale_socket(socket_path: str) -> None:
    """Remove only a provably-dead socket owned by this uid.

    Refuses (RuntimeError) a pre-existing non-socket path, another
    user's file, or a live socket owned by a running host. Never
    unlinks anything else.
    """
    try:
        info = os.lstat(socket_path)
    except FileNotFoundError:
        return
    if not stat.S_ISSOCK(info.st_mode):
        raise RuntimeError(f"refusing to replace non-socket path: {socket_path}")
    if info.st_uid != os.geteuid():
        raise RuntimeError(f"refusing to replace another user's socket: {socket_path}")
    probe = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    probe.settimeout(0.5)
    try:
        probe.connect(socket_path)
    except ConnectionRefusedError:
        os.unlink(socket_path)  # stale socket, provably ours: safe to clear
        return
    except OSError as exc:
        raise RuntimeError(f"cannot probe existing socket {socket_path}: {exc}") from exc
    finally:
        probe.close()
    raise RuntimeError(f"a live host already owns the socket: {socket_path}")


def _unlink_owned(socket_path: str, inode: int) -> None:
    try:
        info = os.lstat(socket_path)
    except FileNotFoundError:
        return
    if stat.S_ISSOCK(info.st_mode) and info.st_ino == inode:
        try:
            os.unlink(socket_path)
        except OSError:
            pass


def _peer_uid(conn: socket.socket) -> int:
    raw = conn.getsockopt(socket.SOL_SOCKET, _SO_PEERCRED, struct.calcsize("iII"))
    _pid, uid, _gid = struct.unpack("iII", raw)
    return uid


class NativeHost:
    """Relays daemon ops to the extension worker and back."""

    FORWARDED_OPS = frozenset(
        {"probe", "read", "send", "register", "stop", "status", "tabOrigin"}
    )

    def __init__(
        self,
        client_reader,
        client_writer,
        *,
        request_timeout: float = DEFAULT_REQUEST_TIMEOUT_SECONDS,
    ) -> None:
        self.port = ExtensionPortClient(
            client_reader, client_writer, request_timeout=request_timeout
        )
        self._bound_path: str | None = None
        self._bound_inode: int | None = None

    def start(self) -> None:
        self.port.start()

    def handle_daemon_message(self, message: dict) -> dict:
        request_id = message.get("id")
        op = message.get("op")
        try:
            if op == "pollEvents":
                return {
                    "id": request_id,
                    "ok": True,
                    "result": {"events": self.port.drain_events()},
                }
            if op not in self.FORWARDED_OPS:
                return {"id": request_id, "ok": False, "error": "unsupported_op"}
            forwarded = {k: v for k, v in message.items() if k != "id"}
            result = self.port.request(forwarded)
            return {"id": request_id, "ok": True, "result": result}
        except AckLost:
            return {"id": request_id, "ok": False, "error": "ack_lost", "uncertain": True}
        except PreDispatchRefused as exc:
            return {
                "id": request_id,
                "ok": False,
                "error": exc.reason,
                "pre_dispatch": True,
            }
        except HostError as exc:
            return {"id": request_id, "ok": False, "error": exc.reason}

    def bind_daemon(self, socket_path: str) -> socket.socket:
        """Validate the environment and bind+listen the daemon socket.

        Raises RuntimeError on any hardening violation (callers must
        treat that as fatal - never fall back to a weaker location).
        """
        _validate_socket_parent(socket_path)
        _clear_stale_socket(socket_path)
        previous_umask = os.umask(0o077)
        server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        try:
            server.bind(socket_path)
        finally:
            os.umask(previous_umask)
        inode = os.lstat(socket_path).st_ino
        try:
            os.chmod(socket_path, 0o600)
            mode = stat.S_IMODE(os.lstat(socket_path).st_mode)
            if mode & 0o077:
                raise RuntimeError(f"daemon socket is group/world accessible: {socket_path}")
        except BaseException:
            server.close()
            _unlink_owned(socket_path, inode)
            raise
        server.listen(4)
        server.settimeout(0.25)
        self._bound_path = socket_path
        self._bound_inode = inode
        return server

    def serve_daemon(
        self, socket_path: str, stop_event: threading.Event | None = None
    ) -> None:
        server = self.bind_daemon(socket_path)
        self._serve_loop(server, stop_event)

    def _serve_loop(
        self, server: socket.socket, stop_event: threading.Event | None = None
    ) -> None:
        try:
            while stop_event is None or not stop_event.is_set():
                try:
                    conn, _ = server.accept()
                except TimeoutError:
                    continue
                except OSError:
                    break
                threading.Thread(
                    target=self._serve_connection, args=(conn,), daemon=True
                ).start()
        finally:
            server.close()
            if self._bound_path is not None and self._bound_inode is not None:
                _unlink_owned(self._bound_path, self._bound_inode)

    def _serve_connection(self, conn: socket.socket) -> None:
        try:
            peer = _peer_uid(conn)
        except (OSError, struct.error):
            conn.close()
            return  # fail closed: peer credentials unverifiable
        if peer != os.geteuid():
            conn.close()
            return
        stream = conn.makefile("rwb")
        try:
            while True:
                try:
                    message = read_frame(stream)
                except (OSError, ValueError):
                    return
                if message is None:
                    return
                reply = self.handle_daemon_message(message)
                try:
                    write_frame(stream, reply)
                except (OSError, ValueError):
                    return
        finally:
            try:
                stream.close()
            except OSError:
                pass
            conn.close()


class DaemonChannel:
    """Daemon-side client for the native host (a BrowserHost)."""

    def __init__(self, socket_path: str, *, timeout: float = 35.0) -> None:
        self._socket_path = socket_path
        self._timeout = float(timeout)
        self._sock: socket.socket | None = None
        self._stream = None
        self._next_id = 1
        self._lock = threading.Lock()

    def connect(self) -> None:
        self._invalidate()
        self._sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self._sock.settimeout(self._timeout)
        self._sock.connect(self._socket_path)
        self._stream = self._sock.makefile("rwb")

    def _invalidate(self) -> None:
        if self._stream is not None:
            try:
                self._stream.close()
            except OSError:
                pass
            self._stream = None
        if self._sock is not None:
            try:
                self._sock.close()
            except OSError:
                pass
            self._sock = None

    def close(self) -> None:
        self._invalidate()

    def request(self, message: dict) -> dict:
        if self._stream is None:
            raise HostError("host_disconnected")
        with self._lock:
            request_id = self._next_id
            self._next_id += 1
            outgoing = dict(message)
            outgoing["id"] = request_id
            try:
                write_frame(self._stream, outgoing)
                reply = read_frame(self._stream)
            except TimeoutError as exc:
                self._invalidate()
                raise HostError("host_timeout") from exc
            except ValueError as exc:
                self._invalidate()
                raise HostError("host_protocol_error") from exc
            except OSError as exc:
                self._invalidate()
                raise HostError("host_disconnected") from exc
            if reply is None or reply.get("id") != request_id:
                self._invalidate()
                raise HostError("host_protocol_error")
            if not reply.get("ok", False):
                error = str(reply.get("error") or "extension_error")
                if reply.get("pre_dispatch") is True:
                    raise PreDispatchRefused(error)
                if error == "ack_lost":
                    raise AckLost(error)
                raise HostError(error)
            return reply.get("result") or {}

    # BrowserHost seam ---------------------------------------------------------

    def probe(self, tab_id: int) -> dict:
        return self.request({"op": "probe", "tabId": tab_id})

    def tab_origin(self, tab_id: int) -> str | None:
        return self.request({"op": "tabOrigin", "tabId": tab_id}).get("origin")

    def read_messages(self, tab_id: int, after_node_id: int, limit: int) -> list[dict]:
        # The worker resolves bindingId -> tab; the daemon channel passes
        # the binding through the transport's registered binding instead.
        raise HostError("read_requires_binding")

    def read_for_binding(
        self, binding_id: str, after_node_id: int, limit: int
    ) -> list[dict]:
        result = self.request(
            {
                "op": "read",
                "bindingId": binding_id,
                "afterNodeId": after_node_id,
                "limit": limit,
            }
        )
        return list(result) if isinstance(result, list) else []

    def compose_and_send(
        self, tab_id: int, text: str, attempt_id: str, identity: dict
    ) -> dict:
        raise HostError("send_requires_binding")

    def send_for_binding(
        self, binding_id: str, text: str, attempt_id: str
    ) -> dict:
        return self.request(
            {
                "op": "send",
                "bindingId": binding_id,
                "text": text,
                "attemptId": attempt_id,
            }
        )

    def register_binding(self, binding: dict) -> None:
        self.request({"op": "register", "binding": binding})

    def stop_session(self, session_id: str) -> None:
        self.request({"op": "stop", "sessionId": session_id, "reason": "owner_stop"})

    def poll_events(self) -> list[dict]:
        result = self.request({"op": "pollEvents"})
        return list(result.get("events") or [])


def default_socket_path() -> str:
    env = os.environ.get("ELARIA_BROWSER_LINK_SOCK")
    if env:
        return env
    runtime = os.environ.get("XDG_RUNTIME_DIR")
    if not runtime:
        raise RuntimeError(
            "XDG_RUNTIME_DIR is not set; refusing unsafe /tmp fallback "
            "for the daemon socket (set ELARIA_BROWSER_LINK_SOCK to a "
            "private per-user directory instead)"
        )
    return os.path.join(runtime, "elaria-browser-link.sock")


def _env_request_timeout() -> float:
    raw = os.environ.get("ELARIA_BROWSER_LINK_REQUEST_TIMEOUT")
    if raw is None:
        return DEFAULT_REQUEST_TIMEOUT_SECONDS
    try:
        value = float(raw)
    except ValueError as exc:
        raise RuntimeError("ELARIA_BROWSER_LINK_REQUEST_TIMEOUT is not a number") from exc
    if not 0.05 <= value <= 300:
        raise RuntimeError("ELARIA_BROWSER_LINK_REQUEST_TIMEOUT outside [0.05, 300]")
    return value


def main() -> int:
    try:
        request_timeout = _env_request_timeout()
        socket_path = default_socket_path()
    except RuntimeError as exc:
        print(f"elaria-browser-link: {exc}", file=sys.stderr, flush=True)
        return 2
    host = NativeHost(
        sys.stdin.buffer, sys.stdout.buffer, request_timeout=request_timeout
    )
    try:
        server = host.bind_daemon(socket_path)
    except (RuntimeError, OSError) as exc:
        print(
            f"elaria-browser-link: cannot bind daemon socket: {exc}",
            file=sys.stderr,
            flush=True,
        )
        return 2
    host.start()
    print(
        f"elaria-browser-link native host: daemon socket {socket_path}",
        file=sys.stderr,
        flush=True,
    )
    threading.Thread(target=host._serve_loop, args=(server,), daemon=True).start()
    host.port.wait_closed()
    print(
        "elaria-browser-link: extension port closed; exiting",
        file=sys.stderr,
        flush=True,
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
