"""One tool for background jobs: say a short command to Elaria's own hands.

A small MCP server on stdin/stdout, started by `helper.py`. It decides nothing:
the daemon parses the command and refuses whatever is not trivially undone.
"""

from __future__ import annotations

import json
import sys

_ABOUT = (
    "Control this laptop with one short command. Examples: \"open spotify\", \"open youtube\", "
    "\"volume 30\", \"pause\", \"next song\", \"brightness 60\", \"take a screenshot\", "
    "\"remind me at 5pm to call the bank\", \"find budget\", \"what's in my downloads\", "
    "\"switch to chrome\", \"what windows are open\", \"scroll down\", \"open notes.html\" "
    "(a file you just saved here). Closing apps, clicking, typing and messages are refused.")


def answer(asked: dict, send) -> dict | None:
    method, number = asked.get("method"), asked.get("id")
    if number is None:
        return None
    if method == "initialize":
        made = {"protocolVersion": asked.get("params", {}).get("protocolVersion", "2025-06-18"),
                "capabilities": {"tools": {}}, "serverInfo": {"name": "elaria", "version": "1"}}
    elif method == "tools/list":
        made = {"tools": [{"name": "laptop", "description": _ABOUT, "inputSchema": {
            "type": "object", "properties": {"command": {"type": "string"}}, "required": ["command"]}}]}
    elif method == "tools/call":
        command = str(asked.get("params", {}).get("arguments", {}).get("command") or "")
        try:
            reply = send(command)
            text, bad = str(reply.get("text")), not reply.get("ok")
        except Exception as exc:
            text, bad = f"The laptop didn't answer ({type(exc).__name__}).", True
        made = {"content": [{"type": "text", "text": text}], "isError": bad}
    elif method == "ping":
        made = {}
    else:
        return {"jsonrpc": "2.0", "id": number, "error": {"code": -32601, "message": "not here"}}
    return {"jsonrpc": "2.0", "id": number, "result": made}


def main() -> None:
    import os
    from pathlib import Path

    from .ipc import call

    socket = Path(sys.argv[1])

    def send(command: str) -> dict:
        return call(socket, "desk.do", {"command": command, "folder": os.getcwd()}, timeout=30.0)

    for line in sys.stdin:
        try:
            reply = answer(json.loads(line), send)
        except ValueError:
            continue
        if reply is not None:
            print(json.dumps(reply), flush=True)


if __name__ == "__main__":
    main()
