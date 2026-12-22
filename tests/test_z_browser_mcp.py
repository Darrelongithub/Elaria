"""Browser MCP adapter tests (Z-owned): fake MCP server + synthetic pages.

The fake server implements the Browser MCP ``browser`` command
language over synthetic pages (no real Browser MCP, Chrome, or Arena
is involved — installs and live sends are out of scope this round).
``eval`` jobs are located by the inert marker comment the adapter
embeds in its JS; the fake executes the job against the synthetic
page in Python while a real Browser MCP server would run the JS in
the page. Adapter logic (identity, slicing, completeness, gating)
is identical either way.
"""

from __future__ import annotations

import base64
import hashlib
import json
import re

import pytest

from assistant.browser_link import (
    AckLost,
    BrowserMcpHost,
    HostError,
    McpToolError,
    McpTransportError,
    PreDispatchRefused,
    ScopedTabTransport,
    SendState,
)
from assistant.browser_link.browser_mcp_host import _quote
from assistant.browser_link.mcp_client import McpClient

ARENA = "https://arena.example"
PAUSED_MESSAGE = "The user paused Browser MCP. Ask them to click Resume in its popup"


def utf16_units(text: str) -> int:
    return len(text.encode("utf-16-le")) // 2


def tokenize(line: str) -> list[str]:
    tokens: list[str] = []
    cur: list[str] = []
    in_quote = False
    i = 0
    while i < len(line):
        ch = line[i]
        if in_quote:
            if ch == "\\" and i + 1 < len(line):
                nxt = line[i + 1]
                cur.append({"n": "\n", "t": "\t"}.get(nxt, nxt))
                i += 2
                continue
            if ch == '"':
                in_quote = False
            else:
                cur.append(ch)
            i += 1
            continue
        if ch == '"':
            in_quote = True
        elif ch.isspace():
            if cur:
                tokens.append("".join(cur))
                cur = []
        else:
            cur.append(ch)
        i += 1
    if cur:
        tokens.append("".join(cur))
    return tokens


class FakeMcpPage:
    """Synthetic page: rows + composer + identity markers (provisional)."""

    def __init__(
        self,
        *,
        path: str = "/chat/conv-1",
        conversation_key: str | None = "conv-1",
        title: str = "Arena",
        window_id: int = 1,
        rows: list[dict] | None = None,
        composer_value: str = "",
        composer_present: bool = True,
        send_present: bool = True,
        login_wall: bool = False,
        streaming: bool = False,
    ) -> None:
        self.path = path
        self.conversation_key = conversation_key
        self.title = title
        self.window_id = window_id
        self.rows: list[dict] = list(rows or [])
        self.composer_value = composer_value
        self.composer_present = composer_present
        self.send_present = send_present
        self.login_wall = login_wall
        self.streaming = streaming
        self.clicks = 0
        self.page_instance = "page-initial"
        self.mutate_after_slice = None  # callable(page) applied once
        self._mutated = False
        self.on_stage = None  # callable() hook after successful staging

    @property
    def url(self) -> str:
        return ARENA + self.path

    @property
    def origin(self) -> str:
        return ARENA

    def navigate(self, path: str) -> None:
        self.path = path
        self.page_instance = "page-" + str(abs(hash((path, len(self.rows), id(self)))) % 10**8)

    def seed(self, speaker: str, text: str, **kw) -> None:
        row = {
            "text": text,
            "message_id": kw.get("message_id", f"m-{len(self.rows) + 1}"),
            "role": {"assistant": "assistant", "owner": "own", "user": "own"}.get(speaker, speaker),
            "role_verified": kw.get("role_verified", speaker in ("assistant", "owner", "user")),
            "complete_state": kw.get("complete_state", "complete"),
            "truncated_attr": kw.get("truncated_attr", False),
        }
        self.rows.append(row)

    # -- eval jobs ---------------------------------------------------------

    def probe(self) -> dict:
        return {
            "origin": self.origin,
            "url": self.url,
            "conversationKey": self.conversation_key,
            "pageInstanceId": self.page_instance,
            "loginWall": self.login_wall,
            "composerPresent": self.composer_present,
            "composerIndex": 0 if self.composer_present else -1,
            "composerEmpty": (self.composer_value == "") if self.composer_present else None,
            "composerUnits": utf16_units(self.composer_value) if self.composer_present else None,
            "composerKind": "textarea" if self.composer_present else None,
            "composerCount": 1 if self.composer_present else 0,
            "sendPresent": self.send_present,
            "sendIndex": 0 if self.send_present else -1,
            "sendCount": 1 if self.send_present else 0,
            "pageStreaming": self.streaming,
            "messageNodeCount": len(self.rows),
        }

    def identity(self) -> dict:
        p = self.probe()
        return {
            "origin": p["origin"],
            "url": p["url"],
            "conversationKey": p["conversationKey"],
            "pageInstanceId": p["pageInstanceId"],
            "composerPresent": p["composerPresent"],
            "composerIndex": p["composerIndex"],
            "composerUnits": p["composerUnits"],
            "sendPresent": p["sendPresent"],
            "sendIndex": p["sendIndex"],
        }

    @staticmethod
    def _fnv_digest(text: str) -> str:
        value = 0x811C9DC5
        raw = text.encode("utf-16-le")
        for i in range(0, len(raw), 2):
            unit = raw[i] | (raw[i + 1] << 8)
            value ^= unit
            value = (value * 0x01000193) & 0xFFFFFFFF
        return f"{value:08x}"

    def _meta(self, row: dict) -> dict:
        text = row["text"]
        completion = row["complete_state"]
        if completion == "complete" and self.streaming:
            completion = "streaming"
        return {
            "messageId": row["message_id"],
            "role": row["role"],
            "roleVerified": row["role_verified"],
            "completionState": completion,
            "truncatedAttr": row["truncated_attr"],
            "totalCp": len(list(text)),
            "totalUnits": utf16_units(text),
            "digest": self._fnv_digest(text),
            "totalBytes": len(text.encode("utf-8")),
        }

    def rows_meta(self, start: int, count: int) -> dict:
        return {
            "total": len(self.rows),
            "pageStreaming": self.streaming,
            "rows": [self._meta(r) for r in self.rows[start : start + count]],
        }

    def row_slice(self, index: int, a: int, b: int) -> dict:
        if index >= len(self.rows):
            return {"missing": True}
        text = self.rows[index]["text"]
        cps = list(text)
        piece = "".join(cps[a:b])
        out = {
            "missing": False,
            "totalCp": len(cps),
            "totalUnits": utf16_units(text),
            "digest": self._fnv_digest(text),
            "totalBytes": len(text.encode("utf-8")),
            "b64": base64.b64encode(piece.encode("utf-8")).decode(),
            "cpCount": max(0, min(b, len(cps)) - min(a, len(cps))),
        }
        if self.mutate_after_slice is not None and not self._mutated:
            self._mutated = True
            self.mutate_after_slice(self)
        return out

    def stage_draft(self, text: str) -> dict:
        if not self.composer_present:
            return {"present": False}
        if self.composer_value != "":
            return {"present": True, "nonempty": True}
        self.composer_value = text
        if self.on_stage is not None:
            self.on_stage()
        return {"present": True, "staged": True, "units": utf16_units(text)}

    def verify_staged(self) -> dict:
        if not self.composer_present:
            return {"present": False}
        return {
            "present": True,
            "units": utf16_units(self.composer_value),
            "sha256": hashlib.sha256(self.composer_value.encode("utf-8")).hexdigest(),
        }

    def deliver_click(self) -> None:
        self.clicks += 1
        if self.composer_value != "":
            self.rows.append(
                {
                    "text": self.composer_value,
                    "message_id": f"own-{self.clicks}",
                    "role": "own",
                    "role_verified": True,
                    "complete_state": "complete",
                    "truncated_attr": False,
                }
            )
            self.composer_value = ""


class FakeBrowserMcpServer:
    """Stateful fake of the Browser MCP ``browser`` tool (command DSL)."""

    def __init__(self) -> None:
        self.tabs: dict[int, FakeMcpPage] = {}
        self.tab_browser: dict[int, str] = {}
        self.opened: set[int] = set()
        self.current: int | None = None
        self.browsers: dict[str, dict] = {
            "b1": {"id": "b1", "label": "Chrome", "connected": True, "pairing": "paired", "paused": False}
        }
        self.target_browser = "b1"
        self.paused = False
        self.drop_click: str | None = None  # "deliver" | "lose"
        self.truncate_slices = False
        self._next_tab = 100

    # -- fixture helpers -----------------------------------------------------

    def add_tab(self, page: FakeMcpPage, *, browser: str = "b1", opened: bool = False) -> int:
        self._next_tab += 1
        tab_id = self._next_tab
        self.tabs[tab_id] = page
        self.tab_browser[tab_id] = browser
        if opened:
            self.opened.add(tab_id)
        if self.current is None:
            self.current = tab_id
        return tab_id

    # -- tool entrypoint -------------------------------------------------------

    def call_browser(self, commands: str, *, timeout: float | None = None) -> str:
        out: list[str] = []
        for line in commands.split("\n"):
            line = line.strip()
            if not line:
                continue
            if self.paused:
                raise McpToolError(PAUSED_MESSAGE)
            out.extend(self._run_line(tokenize(line)))
        return "\n".join(out)

    def _page(self) -> FakeMcpPage:
        if self.current is None or self.current not in self.tabs:
            raise McpToolError("There's no tab yet: use `goto <url>`, or `tab list`")
        return self.tabs[self.current]

    def _run_line(self, tokens: list[str]) -> list[str]:
        if not tokens:
            return []
        cmd = tokens[0]
        if cmd == "tab":
            return self._tab(tokens)
        if cmd == "browser":
            return self._browser(tokens)
        if cmd == "eval":
            return [self._eval(tokens[1])]
        if cmd == "click":
            return self._click(tokens)
        if cmd == "fill":
            page = self._page()
            page.composer_value = tokens[2] if len(tokens) > 2 else ""
            return [f"✓ filled {tokens[1] if len(tokens) > 1 else ''}"]
        if cmd == "get":
            return [self._get(tokens)]
        if cmd == "wait":
            return ["✓ waited"]
        raise McpToolError(f"Unknown command: {cmd}")

    def _tab(self, tokens: list[str]) -> list[str]:
        sub = tokens[1] if len(tokens) > 1 else ""
        if sub == "list":
            if not self.tabs:
                return ["(no tabs)"]
            lines = []
            several = len(self.browsers) > 1
            for tab_id, page in self.tabs.items():
                star = "*" if tab_id == self.current else " "
                label = f" [{self.browsers[self.tab_browser[tab_id]]['label']}]" if several else ""
                marks = []
                if tab_id in self.opened:
                    marks.append("yours")
                if tab_id == self.current:
                    marks.append("active")
                mark_txt = f" ({', '.join(marks)})" if marks else ""
                lines.append(
                    f"{star} {tab_id}{label} {json.dumps(page.title[:80])} — {page.url[:120]}{mark_txt}"
                )
            return lines
        if sub == "select":
            tab_id = int(tokens[2])
            if tab_id not in self.tabs:
                raise McpToolError(f"There's no tab {tab_id}. Run `tab list`")
            self.current = tab_id
            return []
        if sub == "new":
            url = tokens[2] if len(tokens) > 2 and not tokens[2].startswith("--") else None
            browser = self.target_browser
            if "--browser" in tokens:
                name = tokens[tokens.index("--browser") + 1]
                match = [b for b in self.browsers.values() if b["label"] == name or b["id"] == name]
                if not match:
                    raise McpToolError(f"There's no browser {json.dumps(name)}. Run `browser list`")
                browser = match[0]["id"]
            path = "/"
            key = None
            if url:
                m = re.search(r"(/chat/([^/?#]+))", url)
                if m:
                    path, key = m.group(1), m.group(2)
                else:
                    path = re.sub(r"^https?://[^/]+", "", url) or "/"
            page = FakeMcpPage(path=path, conversation_key=key, window_id=1)
            tab_id = self.add_tab(page, browser=browser, opened=True)
            self.current = tab_id
            label = self.browsers[browser]["label"]
            note = f"✓ tab {tab_id} in {label}" if len(self.browsers) > 1 else f"✓ tab {tab_id}"
            return [note]
        if sub == "close":
            tab_id = int(tokens[2]) if len(tokens) > 2 else self.current
            if tab_id not in self.opened:
                raise McpToolError(f"Tab {tab_id} isn't one you opened, so it stays open")
            del self.tabs[tab_id]
            self.opened.discard(tab_id)
            if self.current == tab_id:
                self.current = next(iter(self.tabs), None)
            return [f"✓ closed tab {tab_id}"]
        raise McpToolError("tab takes list, new, select or close")

    def _browser(self, tokens: list[str]) -> list[str]:
        sub = tokens[1] if len(tokens) > 1 else ""
        if sub == "list":
            if not self.browsers:
                return ["(no browsers)"]
            lines = []
            for b in self.browsers.values():
                if not b["connected"]:
                    status = "disconnected"
                elif b["pairing"] == "pending":
                    status = "waiting for Allow in its popup"
                else:
                    n = sum(1 for t, bb in self.tab_browser.items() if bb == b["id"])
                    status = f"{n} tab{'s' if n != 1 else ''}{', paused' if b['paused'] else ''}"
                star = "*" if b["id"] == self.target_browser else " "
                lines.append(f"{star} {b['id']} {json.dumps(b['label'])} — {status}")
            return lines
        if sub == "use":
            name = tokens[2]
            match = [b for b in self.browsers.values() if b["label"] == name or b["id"] == name]
            if not match:
                raise McpToolError(f"There's no browser {json.dumps(name)}. Run `browser list`")
            self.target_browser = match[0]["id"]
            return [f"✓ new tabs open in {match[0]['label']}"]
        raise McpToolError("browser takes list or use")

    def _eval(self, js: str) -> str:
        m = re.search(r"/\*elaria-job:(.*?)\*/", js, re.S)
        if not m:
            raise McpToolError("eval: no elaria job marker (fake server only runs adapter jobs)")
        job = json.loads(m.group(1))
        page = self._page()
        op = job["op"]
        if op == "probe":
            result = page.probe()
        elif op == "identity":
            result = page.identity()
        elif op == "origin":
            return json.dumps(page.origin)
        elif op == "url":
            return json.dumps(page.url)
        elif op == "rows_meta":
            result = page.rows_meta(job["start"], job["count"])
        elif op == "row_slice":
            result = page.row_slice(job["index"], job["cpStart"], job["cpEnd"])
            if self.truncate_slices:
                text = json.dumps(result, separators=(",", ":"))
                cut = max(10, len(text) // 2)
                return text[:cut] + f"\n… cut at {cut} of {len(text)} characters: --max all reads the first 75000, or narrow it with `find \"<text>\"`"
        elif op == "stage_draft":
            result = page.stage_draft(job["text"])
        elif op == "verify_staged":
            result = page.verify_staged()
        else:
            raise McpToolError(f"unknown job op {op}")
        return json.dumps(result, separators=(",", ":"), ensure_ascii=False)

    def _click(self, tokens: list[str]) -> list[str]:
        page = self._page()
        if not page.send_present:
            raise McpToolError("send button not found")
        if self.drop_click == "lose":
            page.clicks += 1
            raise McpTransportError("connection_closed")
        page.deliver_click()
        if self.drop_click == "deliver":
            raise McpTransportError("connection_closed")
        return ["✓ clicked"]

    def _get(self, tokens: list[str]) -> str:
        page = self._page()
        what = tokens[1] if len(tokens) > 1 else ""
        if what == "url":
            return page.url
        if what == "value":
            return page.composer_value
        if what == "text":
            return " ".join(" ".join(r["text"].split()) for r in page.rows)
        raise McpToolError(f"get {what} unsupported by fake")


class FakeClock:
    def __init__(self, start: float = 1_700_000_000.0) -> None:
        self._now = float(start)
        self._mono = 0.0

    def now(self) -> float:
        return self._now

    def monotonic(self) -> float:
        return self._mono

    def sleep(self, seconds: float) -> None:
        self._now += seconds
        self._mono += seconds


def make_world():
    server = FakeBrowserMcpServer()
    host = BrowserMcpHost(server)
    clock = FakeClock()
    transport = ScopedTabTransport(host, clock=clock)
    return server, host, clock, transport


def designate(transport, tab_id, session="s1", key="conv-1", ttl=3600):
    out = transport.designate(
        session,
        tab_id,
        expected_origin=ARENA,
        expected_conversation_key=key,
        ttl_seconds=ttl,
    )
    assert out.ok, out.reason
    return out.binding


# --------------------------------------------------------------- MCP client


class ScriptedTransport:
    def __init__(self, lines: list[str]) -> None:
        self.lines = list(lines)
        self.sent: list[str] = []

    def send_line(self, line: str) -> None:
        self.sent.append(line)

    def recv_line(self, timeout: float | None) -> str | None:
        if self.lines:
            return self.lines.pop(0)
        return None

    def close(self) -> None:
        pass


def test_mcp_client_handshake_and_call_skips_notifications():
    transport = ScriptedTransport(
        [
            json.dumps({"jsonrpc": "2.0", "method": "notifications/progress", "params": {}}),
            json.dumps(
                {
                    "jsonrpc": "2.0",
                    "id": 1,
                    "result": {
                        "protocolVersion": "2025-03-26",
                        "capabilities": {"tools": {}},
                        "serverInfo": {"name": "Browser MCP", "version": "2.5.0"},
                    },
                }
            ),
            json.dumps(
                {
                    "jsonrpc": "2.0",
                    "id": 2,
                    "result": {
                        "content": [{"type": "text", "text": "✓ clicked"}],
                        "isError": False,
                    },
                }
            ),
        ]
    )
    client = McpClient(transport)
    client.initialize()
    assert client.server_info["version"] == "2.5.0"
    sent = [json.loads(s) for s in transport.sent]
    assert sent[0]["method"] == "initialize"
    assert sent[0]["params"]["clientInfo"]["name"] == "elaria"
    assert sent[1]["method"] == "notifications/initialized"
    assert client.call_browser("click x") == "✓ clicked"
    call = json.loads(transport.sent[-1])
    assert call["method"] == "tools/call"
    assert call["params"]["name"] == "browser"
    assert call["params"]["arguments"] == {"commands": "click x"}


def test_mcp_client_tool_error_and_eof_and_timeout():
    transport = ScriptedTransport(
        [
            json.dumps({"jsonrpc": "2.0", "id": 1, "result": {"serverInfo": {}}}),
            json.dumps(
                {
                    "jsonrpc": "2.0",
                    "id": 2,
                    "result": {"content": [{"type": "text", "text": "nope"}], "isError": True},
                }
            ),
        ]
    )
    client = McpClient(transport)
    client.initialize()
    with pytest.raises(McpToolError):
        client.call_browser("click x")

    class EofTransport:
        def send_line(self, line):  # noqa: ANN001
            pass

        def recv_line(self, timeout):  # noqa: ANN001
            raise McpTransportError("connection_closed")

        def close(self):
            pass

    with pytest.raises(McpTransportError):
        McpClient(EofTransport()).initialize()

    silent = ScriptedTransport([])
    with pytest.raises(McpTransportError):
        McpClient(silent, request_timeout=0.05).initialize()


# --------------------------------------------------------------- host: tabs


def test_list_tabs_parsing_truncation_and_marks():
    server, host, _clock, _transport = make_world()
    long_url_page = FakeMcpPage(path="/chat/" + "k" * 200, conversation_key="k" * 40, title="T")
    a = server.add_tab(FakeMcpPage(title="One"))
    b = server.add_tab(long_url_page)
    server.opened.add(b)
    server.current = b
    infos = {t.tab_id: t for t in host.list_tabs()}
    assert infos[a].url == ARENA + "/chat/conv-1"
    assert infos[a].window_known is False and infos[a].window_id is None
    assert infos[b].url_truncated is True  # 120-char engine cap
    assert infos[b].selected is True and infos[b].active is True
    assert infos[b].yours is True
    assert infos[a].selected is False


def test_list_browsers_and_open_tab():
    server, host, _clock, _transport = make_world()
    server.browsers["b2"] = {
        "id": "b2", "label": "Work", "connected": True, "pairing": "pending", "paused": True,
    }
    browsers = {b.browser_id: b for b in host.list_browsers()}
    assert browsers["b1"].is_target is True and browsers["b1"].connected is True
    assert browsers["b2"].pairing_pending is True and browsers["b2"].paused is True
    with pytest.raises(HostError) as exc:
        host.open_tab("file:///etc/passwd")
    assert exc.value.reason == "invalid_url"
    info = host.open_tab("https://arena.example/chat/conv-9", browser="Chrome")
    assert info.url == "https://arena.example/chat/conv-9"
    assert server.current == info.tab_id
    listed = {t.tab_id: t for t in host.list_tabs()}
    assert listed[info.tab_id].yours is True


# --------------------------------------------------------------- host: probe/read


def test_probe_fields_and_draft_privacy():
    server, host, _clock, _transport = make_world()
    page = FakeMcpPage(composer_value="owner secret draft")
    tab_id = server.add_tab(page)
    probe = host.probe(tab_id)
    assert probe["origin"] == ARENA
    assert probe["conversationKey"] == "conv-1"
    assert probe["pageInstanceId"] == page.page_instance
    assert probe["composerPresent"] is True
    assert probe["composerEmpty"] is False  # emptiness only …
    assert "owner secret draft" not in json.dumps(probe)  # … never content
    assert host.tab_origin(tab_id) == ARENA


def test_read_messages_exact_slices_and_metadata():
    server, host, _clock, _transport = make_world()
    page = FakeMcpPage()
    page.seed("assistant", "x" * 3000)
    page.seed("owner", "🚀" * 700 + " tail")
    page.seed("assistant", "streaming words", complete_state="streaming")
    page.seed(None, "mystery", message_id=None)
    tab_id = server.add_tab(page)
    rows = host.read_messages(tab_id, 0, 50)
    assert rows[0]["text"] == "x" * 3000 and rows[0]["truncated"] is False
    assert rows[0]["role"] == "assistant" and rows[0]["roleVerified"] is True
    assert rows[0]["completionState"] == "complete"
    assert rows[1]["text"] == "🚀" * 700 + " tail"  # astral slices exact
    assert rows[2]["completionState"] == "streaming"
    assert rows[3]["role"] is None and rows[3]["identityStable"] is False
    assert [r["nodeId"] for r in rows] == [1, 2, 3, 4]
    page.rows[0]["truncated_attr"] = True
    rows2 = host.read_messages(tab_id, 0, 50)
    assert rows2[0]["truncated"] is True and rows2[0]["text"] == ""


def test_read_mutation_mid_slice_and_cap_marker_fail_closed():
    server, host, _clock, _transport = make_world()
    page = FakeMcpPage()
    page.seed("assistant", "a" * 2000)
    tab_id = server.add_tab(page)

    def mutate(p: FakeMcpPage) -> None:
        p.rows[0]["text"] = "b" * 2000

    page.mutate_after_slice = mutate
    rows = host.read_messages(tab_id, 0, 50)
    assert rows[0]["truncated"] is True and rows[0]["text"] == ""

    page2 = FakeMcpPage()
    page2.seed("assistant", "c" * 2000)
    tab2 = server.add_tab(page2)
    server.truncate_slices = True
    rows2 = host.read_messages(tab2, 0, 50)
    assert rows2[0]["truncated"] is True
    server.truncate_slices = False


def test_window_designation_fail_closed_when_unknown():
    server, host, _clock, _transport = make_world()
    tab_id = server.add_tab(FakeMcpPage())
    host.designate_window(7)
    with pytest.raises(HostError) as exc:
        host.probe(tab_id)
    assert exc.value.reason == "window_identity_unavailable"
    host.designate_window(None)
    assert host.probe(tab_id)["origin"] == ARENA
    # Parser captures a window id when a future tool surface prints one.
    info = host._parse_tab_line('* 55 "T" — https://x.example/chat/a (window 7, yours)')
    assert info is not None and info.window_id == 7 and info.window_known is True


def test_stop_latch_and_extension_pause_mapping():
    server, host, _clock, _transport = make_world()
    tab_id = server.add_tab(FakeMcpPage())
    host.register_binding({"tabId": tab_id, "sessionId": "s1"})
    host.stop_session("s1")
    with pytest.raises(HostError) as exc:
        host.probe(tab_id)
    assert exc.value.reason == "session_stopped"

    server2, host2, _c2, _t2 = make_world()
    tab2 = server2.add_tab(FakeMcpPage())
    server2.paused = True
    with pytest.raises(HostError) as exc2:
        host2.probe(tab2)
    assert exc2.value.reason == "browser_paused"


def test_generated_js_never_schedules_page_work():
    _server, host, _clock, _transport = make_world()
    for job in (
        {"op": "probe"},
        {"op": "identity"},
        {"op": "rows_meta", "start": 0, "count": 1},
        {"op": "row_slice", "index": 0, "cpStart": 0, "cpEnd": 10},
        {"op": "stage_draft", "index": 0, "text": "hi"},
        {"op": "verify_staged", "index": 0},
    ):
        js = host._build_js(job)
        assert "setTimeout" not in js and "setInterval" not in js
        assert ".click(" not in js  # submit is a Playwright click command only


# --------------------------------------------------------------- transport over MCP host


def test_transport_desiginate_read_send_roundtrip():
    server, _host, _clock, transport = make_world()
    page_a = FakeMcpPage(path="/chat/conv-a", conversation_key="conv-a")
    page_a.seed("assistant", "hello from a", message_id="a1")
    page_b = FakeMcpPage(path="/chat/conv-b", conversation_key="conv-b")
    tab_a = server.add_tab(page_a)
    tab_b = server.add_tab(page_b)
    bind_a = designate(transport, tab_a, key="conv-a")
    bind_b = designate(transport, tab_b, key="conv-b")
    rows = transport.read(bind_a, after_node_id=0).messages
    assert rows[0]["text"] == "hello from a"
    assert rows[0]["speaker"] == "assistant"
    assert rows[0]["metadata_verified"] is True
    out = transport.send(bind_b, "reply to b", attempt_id="mcp-send-1")
    assert out.state is SendState.CONFIRMED, out
    assert page_b.clicks == 1
    assert [r["text"] for r in page_b.rows] == ["reply to b"]


def test_owner_draft_never_overwritten():
    server, _host, _clock, transport = make_world()
    page = FakeMcpPage(composer_value="owner typing…")
    tab_id = server.add_tab(page)
    binding = designate(transport, tab_id)
    out = transport.send(binding, "our text", attempt_id="mcp-draft")
    assert out.state in (SendState.REFUSED, SendState.STOPPED), out
    assert out.reason == "composer_not_empty"
    assert page.clicks == 0
    assert page.composer_value == "owner typing…"


def test_wrong_conversation_and_stale_identity_refused():
    server, _host, _clock, transport = make_world()
    page = FakeMcpPage()
    tab_id = server.add_tab(page)
    bad = transport.designate(
        "s1", tab_id, expected_origin=ARENA,
        expected_conversation_key="conv-other", ttl_seconds=3600,
    )
    assert not bad.ok and bad.reason == "conversation_mismatch"
    binding = designate(transport, tab_id)
    page.navigate("/chat/conv-1")  # new page instance (reload/nav)
    out = transport.send(binding, "hello", attempt_id="mcp-stale")
    assert out.state is SendState.STOPPED, out
    assert page.clicks == 0


def test_stop_before_and_during_dispatch_zero_clicks():
    server, host, _clock, transport = make_world()
    page = FakeMcpPage()
    tab_id = server.add_tab(page)
    binding = designate(transport, tab_id)
    transport.stop("s1")
    out = transport.send(binding, "hello", attempt_id="mcp-stop-before")
    assert out.state is SendState.STOPPED, out
    assert page.clicks == 0

    server2, host2, _c2, transport2 = make_world()
    page2 = FakeMcpPage()
    tab2 = server2.add_tab(page2)
    binding2 = designate(transport2, tab2)
    page2.on_stage = lambda: host2.stop_session("s1")  # stop lands mid-compose
    out2 = transport2.send(binding2, "hello", attempt_id="mcp-stop-during")
    assert out2.state is SendState.STOPPED, out2
    assert page2.clicks == 0


def test_uncertain_click_never_retried_and_reconciles():
    # Ack lost but delivered: readback reconcile confirms (no 2nd click).
    server, _host, _clock, transport = make_world()
    page = FakeMcpPage()
    tab_id = server.add_tab(page)
    binding = designate(transport, tab_id)
    server.drop_click = "deliver"
    out = transport.send(binding, "did it land", attempt_id="mcp-acklost")
    assert out.state is SendState.CONFIRMED, out
    assert page.clicks == 1

    # Ack lost and not delivered: UNCERTAIN, exactly one click, no retry.
    server2, _h2, _c2, transport2 = make_world()
    page2 = FakeMcpPage()
    tab2 = server2.add_tab(page2)
    binding2 = designate(transport2, tab2)
    server2.drop_click = "lose"
    out2 = transport2.send(binding2, "lost text", attempt_id="mcp-lost", deadline_seconds=1)
    assert out2.state is SendState.UNCERTAIN, out2
    assert page2.clicks == 1
    again = transport2.send(binding2, "lost text", attempt_id="mcp-lost", deadline_seconds=1)
    assert again.state is SendState.REFUSED
    assert page2.clicks == 1


def test_long_message_portions_and_capacity_via_mcp_host():
    server, _host, _clock, transport = make_world()
    page = FakeMcpPage()
    tab_id = server.add_tab(page)
    binding = designate(transport, tab_id)
    text = ("x" * 600 + "\n") * 3 + "y" * 197  # reviewer case, 2000 chars
    # No evidence: over known 2000 default? 2000 fits default single.
    assert transport.register_long_message_evidence(
        binding, single_draft_capacity_chars=1000, continuation_verified=True
    )["ok"] is True
    out = transport.send(binding, text, attempt_id="mcp-plan", portion_consent=True)
    assert out.state is SendState.CONFIRMED, out
    assert out.parts_total == 2
    assert [r["text"] for r in page.rows] == [text[:1000], text[1000:]]

    server2, _h2, _c2, transport2 = make_world()
    page2 = FakeMcpPage()
    tab2 = server2.add_tab(page2)
    binding2 = designate(transport2, tab2)
    assert transport2.register_long_message_evidence(
        binding2, single_draft_capacity_chars=1000, continuation_verified=False
    )["ok"] is True
    out2 = transport2.send(
        binding2, text, attempt_id="mcp-noicont", portion_consent=True
    )
    assert out2.state is SendState.REFUSED, out2
    assert page2.clicks == 0


def test_new_tab_flow_and_fallback_host_capability_gate():
    server, _host, _clock, transport = make_world()
    info = transport.open_tab("https://arena.example/chat/conv-new")
    binding = designate(transport, info.tab_id, key="conv-new")
    out = transport.send(binding, "to new tab", attempt_id="mcp-newtab")
    assert out.state is SendState.CONFIRMED, out

    class LegacyHost:
        def probe(self, tab_id):
            raise HostError("nope")

        def tab_origin(self, tab_id):
            return None

        def read_messages(self, tab_id, after_node_id, limit):
            return []

        def compose_and_send(self, tab_id, text, attempt_id, identity):
            return {"clicked": False, "reason": "nope"}

        def register_binding(self, binding):
            pass

        def stop_session(self, session_id):
            pass

    legacy = ScopedTabTransport(LegacyHost())
    with pytest.raises(HostError) as exc:
        legacy.list_tabs()
    assert exc.value.reason == "tab_management_unavailable"


def test_compose_pre_click_failures_are_predispatch_not_uncertain():
    server, host, _clock, _transport = make_world()
    page = FakeMcpPage()
    tab_id = server.add_tab(page)
    identity = {
        "origin": ARENA,
        "conversationKey": "conv-1",
        "pageInstanceId": page.page_instance,
    }
    # Wrong identity → PreDispatchRefused (certain not-sent).
    wrong = dict(identity, conversationKey="conv-other")
    with pytest.raises(PreDispatchRefused):
        host.compose_and_send(tab_id, "hi", "a1", wrong)
    assert page.clicks == 0
    # Send button missing → refused before staging anything.
    page2 = FakeMcpPage(send_present=False)
    tab2 = server.add_tab(page2)
    with pytest.raises(PreDispatchRefused):
        host.compose_and_send(tab2, "hi", "a2", identity)
    assert page2.composer_value == "" and page2.clicks == 0
    # Click-stage ambiguity → AckLost (never assumed not-sent).
    page3 = FakeMcpPage()
    tab3 = server.add_tab(page3)
    server.drop_click = "lose"
    with pytest.raises(AckLost):
        host.compose_and_send(tab3, "hi", "a3", identity)
    assert page3.clicks == 1
