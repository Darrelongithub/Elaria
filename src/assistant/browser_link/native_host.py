"""Native-messaging host relay (local prototype, issue #223 Phase 2).

Topology: Chrome launches this process as the native host
(`com.elaria.arena_link`); its stdio is the framed extension channel.
The Elaria daemon connects over a per-user Unix socket and issues the
same framed ops; the host relays each op to the extension service
worker over the native port and returns its reply. This process never
touches the page itself — all browser effects happen in the extension
worker via `chrome.scripting` into the designated tab.

Daemon-requested ops are forwarded verbatim (op names match the
service worker): probe, read, send, register, stop, status, tabOrigin.
Extension-originated events (e.g. popup designation) are queued and
fetched by the daemon with the host-local `pollEvents` op. Stdout is
reserved for protocol frames; diagnostics go to stderr only, and no
message content is ever logged.
"""

from __future__ import annotations

import os
import socket
import sys
import threading

from .contract import AckLost, HostError
from .framing import read_frame, write_frame

_REQUEST_TIMEOUT_SECONDS = 30.0


class _Pending:
    def __init__(self) -> None:
        self.event = threading.Event()
        self.reply: dict | None = None
        self.error: str | None = None


class ExtensionPortClient:
    """Request/response client for the extension service worker port."""

    def __init__(self, reader, writer) -> None:
        self._reader = reader
        self._writer = writer
        self._lock = threading.Lock()
        self._write_lock = threading.Lock()
        self._next_id = 1
        self._pending: dict[int, _Pending] = {}
        self._events: list[dict] = []
        self._reader_thread = threading.Thread(
            target=self._read_loop, name="elaria-extension-reader", daemon=True
        )

    def start(self) -> None:
        self._reader_thread.start()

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

    def request(self, message: dict) -> dict:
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
        if not pending.event.wait(_REQUEST_TIMEOUT_SECONDS):
            with self._lock:
                self._pending.pop(request_id, None)
            raise HostError("host_timeout")
        if pending.error is not None:
            raise HostError(pending.error)
        reply = pending.reply or {}
        if not reply.get("ok", False):
            error = str(reply.get("error") or "extension_error")
            if error == "ack_lost":
                raise AckLost(error)
            raise HostError(error)
        return reply.get("result") or {}

    def drain_events(self) -> list[dict]:
        with self._lock:
            events = self._events
            self._events = []
            return events


class NativeHost:
    """Relays daemon ops to the extension worker and back."""

    FORWARDED_OPS = frozenset(
        {"probe", "read", "send", "register", "stop", "status", "tabOrigin"}
    )

    def __init__(self, client_reader, client_writer) -> None:
        self.port = ExtensionPortClient(client_reader, client_writer)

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
        except HostError as exc:
            return {"id": request_id, "ok": False, "error": exc.reason}

    def serve_daemon(self, socket_path: str) -> None:
        try:
            os.unlink(socket_path)
        except FileNotFoundError:
            pass
        server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        server.bind(socket_path)
        try:
            os.chmod(socket_path, 0o600)
        except OSError:
            pass
        server.listen(4)
        try:
            while True:
                conn, _ = server.accept()
                threading.Thread(
                    target=self._serve_connection, args=(conn,), daemon=True
                ).start()
        except KeyboardInterrupt:
            pass
        finally:
            server.close()

    def _serve_connection(self, conn: socket.socket) -> None:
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

    def __init__(self, socket_path: str) -> None:
        self._socket_path = socket_path
        self._sock: socket.socket | None = None
        self._stream = None
        self._next_id = 1
        self._lock = threading.Lock()

    def connect(self) -> None:
        self._sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self._sock.connect(self._socket_path)
        self._stream = self._sock.makefile("rwb")

    def close(self) -> None:
        if self._stream is not None:
            try:
                self._stream.close()
            except OSError:
                pass
        if self._sock is not None:
            self._sock.close()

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
            except (OSError, ValueError) as exc:
                raise HostError("host_disconnected") from exc
            if reply is None or reply.get("id") != request_id:
                raise HostError("host_protocol_error")
            if not reply.get("ok", False):
                error = str(reply.get("error") or "extension_error")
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
    runtime = os.environ.get("XDG_RUNTIME_DIR") or "/tmp"
    return os.path.join(runtime, "elaria-browser-link.sock")


def main() -> int:
    host = NativeHost(sys.stdin.buffer, sys.stdout.buffer)
    host.start()
    socket_path = default_socket_path()
    print(f"elaria-browser-link native host: daemon socket {socket_path}", file=sys.stderr)
    host.serve_daemon(socket_path)
    return 0


if __name__ == "__main__":
    sys.exit(main())
