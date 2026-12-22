"""Minimal MCP (Model Context Protocol) stdio client for Browser MCP.

Speaks newline-delimited JSON-RPC 2.0 to a Browser MCP server process
(``mcp-server-browsermcp``, the thin stdio front-end of
``@browsermcp/mcp``; see ``browser_mcp_host.py`` for the pinned
candidate and provenance). This is a deliberately small client: the
``initialize`` handshake, ``tools/list``, and ``tools/call`` for the
single ``browser`` tool. It assumes nothing about Elaria beyond the
client identity it presents at handshake — Browser MCP derives the
per-app tab group from that name, so it is stable (``elaria``).

The client is transport-agnostic: anything with
``send_line``/``recv_line``/``close`` works (a subprocess pipe in
production, an in-memory fake in tests). Notifications from the
server are consumed and ignored between request/response pairs.

Nothing here installs or launches anything by itself beyond the
configured server command; pointing it at a real Browser MCP server
is an owner-laptop, isolated-profile step (the server needs
Node >= 24), never part of the fake-based test suite.
"""

from __future__ import annotations

import json
import queue
import subprocess
import threading
import time
from typing import Protocol


class McpTransportError(Exception):
    """The MCP connection/protocol failed; no tool result exists."""


class McpToolError(Exception):
    """The tool returned an error result (``isError``)."""

    def __init__(self, message: str) -> None:
        super().__init__(message)
        self.message = message


class LineTransport(Protocol):
    """Line-oriented byte pipe to the MCP server process."""

    def send_line(self, line: str) -> None: ...

    def recv_line(self, timeout: float | None) -> str | None:
        """Next line, or None on timeout; raises McpTransportError on EOF."""
        ...

    def close(self) -> None: ...


class SubprocessLineTransport:
    """LineTransport over a spawned server process's stdio pipes."""

    def __init__(self, argv: list[str], *, cwd: str | None = None) -> None:
        self._proc = subprocess.Popen(
            argv,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            text=True,
            cwd=cwd,
        )
        self._queue: queue.Queue[str | None] = queue.Queue()
        self._reader = threading.Thread(target=self._pump, daemon=True)
        self._reader.start()

    def _pump(self) -> None:
        assert self._proc.stdout is not None
        try:
            for line in self._proc.stdout:
                self._queue.put(line.rstrip("\n"))
        except Exception:
            pass
        self._queue.put(None)  # EOF sentinel

    def send_line(self, line: str) -> None:
        if self._proc.stdin is None or self._proc.poll() is not None:
            raise McpTransportError("connection_closed")
        try:
            self._proc.stdin.write(line + "\n")
            self._proc.stdin.flush()
        except (BrokenPipeError, OSError) as exc:
            raise McpTransportError("connection_closed") from exc

    def recv_line(self, timeout: float | None) -> str | None:
        try:
            item = self._queue.get(timeout=timeout)
        except queue.Empty:
            return None
        if item is None:
            raise McpTransportError("connection_closed")
        return item

    def close(self) -> None:
        try:
            if self._proc.stdin is not None:
                self._proc.stdin.close()
        except Exception:
            pass
        try:
            self._proc.wait(timeout=5)
        except Exception:
            self._proc.kill()


class McpClient:
    """Synchronous MCP client for the single Browser MCP ``browser`` tool."""

    def __init__(
        self,
        transport: LineTransport,
        *,
        client_name: str = "elaria",
        client_title: str = "Elaria",
        client_version: str = "0.1.0",
        protocol_version: str = "2025-03-26",
        request_timeout: float = 60.0,
    ) -> None:
        self._transport = transport
        self._client_name = client_name
        self._client_title = client_title
        self._client_version = client_version
        self._protocol_version = protocol_version
        self._request_timeout = request_timeout
        self._next_id = 1
        self._initialized = False
        self.server_info: dict = {}

    # -- framing ---------------------------------------------------------

    def _send(self, payload: dict) -> None:
        self._transport.send_line(json.dumps(payload, ensure_ascii=False))

    def _request(self, method: str, params: dict, *, timeout: float | None = None) -> dict:
        req_id = self._next_id
        self._next_id += 1
        self._send({"jsonrpc": "2.0", "id": req_id, "method": method, "params": params})
        deadline = time.monotonic() + (self._request_timeout if timeout is None else timeout)
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise McpTransportError("timeout")
            line = self._transport.recv_line(remaining)
            if line is None:
                continue
            try:
                msg = json.loads(line)
            except (ValueError, TypeError) as exc:
                raise McpTransportError("invalid_json") from exc
            if not isinstance(msg, dict):
                raise McpTransportError("invalid_message")
            if msg.get("id") != req_id:
                continue  # notification or stray response: consume, ignore
            if "error" in msg:
                err = msg.get("error") or {}
                raise McpToolError(str(err.get("message") or "mcp_error")[:200])
            result = msg.get("result")
            if not isinstance(result, dict):
                raise McpTransportError("invalid_result")
            return result

    def _notify(self, method: str, params: dict) -> None:
        self._send({"jsonrpc": "2.0", "method": method, "params": params})

    # -- MCP surface -------------------------------------------------------

    def initialize(self) -> dict:
        result = self._request(
            "initialize",
            {
                "protocolVersion": self._protocol_version,
                "capabilities": {},
                "clientInfo": {
                    "name": self._client_name,
                    "title": self._client_title,
                    "version": self._client_version,
                },
            },
        )
        self._notify("notifications/initialized", {})
        info = result.get("serverInfo")
        self.server_info = info if isinstance(info, dict) else {}
        self._initialized = True
        return result

    def list_tools(self) -> list[dict]:
        if not self._initialized:
            self.initialize()
        result = self._request("tools/list", {})
        tools = result.get("tools")
        return tools if isinstance(tools, list) else []

    def call_tool(self, name: str, arguments: dict, *, timeout: float | None = None) -> dict:
        if not self._initialized:
            self.initialize()
        return self._request(
            "tools/call", {"name": name, "arguments": arguments}, timeout=timeout
        )

    def call_browser(self, commands: str, *, timeout: float | None = None) -> str:
        """Run Browser MCP command lines; return the printed text.

        Raises McpToolError (sanitized message text from the tool
        result) on ``isError``, McpTransportError on connection or
        protocol failure. Callers must never treat a transport error
        on a dispatching call as "not sent" — see the host's AckLost
        mapping.
        """
        result = self.call_tool("browser", {"commands": commands}, timeout=timeout)
        texts: list[str] = []
        for block in result.get("content") or []:
            if isinstance(block, dict) and block.get("type") == "text":
                text = block.get("text")
                if isinstance(text, str):
                    texts.append(text)
        joined = "\n".join(texts)
        if result.get("isError"):
            raise McpToolError(joined[:500] or "tool_error")
        return joined

    def close(self) -> None:
        try:
            self._transport.close()
        except Exception:
            pass
