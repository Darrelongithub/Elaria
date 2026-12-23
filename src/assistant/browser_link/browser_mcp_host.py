"""Browser MCP host: the existing BrowserHost seam over Browser MCP.

Candidate pinned by the manager's evaluation:
``github.com/browsermcp/mcp`` at ``5ea4d2234abb824346f465eed713277f75ed6e2a``
(server ``@browsermcp/mcp`` 2.5.0; deps ``@modelcontextprotocol/sdk``
^1.32.1, ``playwright-core`` 1.65.0, ``ws``, ``zod``; Node >= 24).
Architecture: this host -> MCP stdio client (``mcp_client.py``) ->
thin server -> loopback daemon (127.0.0.1:9010-9012, token in
``~/.browsermcp/daemon.json``) -> paired extension -> CDP. The
extension/native-host path remains the fallback: this host is an
alternative ``BrowserHost`` implementation, and tab-management
passthroughs on the transport fail closed on hosts without them.

Safety posture (unchanged gates, new surface):
- All ``ScopedTabTransport`` semantics apply verbatim (bindings,
  stop latch, scan taint on truncated/unverifiable rows, portion
  plan, evidence registry, ledger/no-retry): this host only
  translates probe/read/compose to Browser MCP tool calls.
- Reads are exact and chunked via ``eval`` slices with per-row
  total-length revalidation (mutation/truncation/cap-marker ->
  truncated row -> transport scan taints). ``get text`` is never
  used for transcripts: it normalizes whitespace and caps output.
- Sends stage in-page with a synchronous emptiness guard (owner
  drafts are never overwritten), verify the staged text hash
  in-page, and only then click once. Any click-stage failure is
  ``AckLost`` (uncertain, never retried); pre-click failures are
  ``PreDispatchRefused`` (certain not-sent).
- No scheduled/asynchronous page actions are ever injected: every
  eval function is synchronous except the read-only staged-hash
  verification. Work a page itself scheduled is outside our
  control (manager finding) and surfaces as uncertainty, never as
  assumed-not-sent.
- Arena selectors/roles/completion markers below MIRROR the
  extension adapter's unverified placeholders. They remain
  UNVERIFIED against real Arena until the owner-witnessed pilot;
  absent markers yield unverified/unknown rows (fail closed).

Window designation: Browser MCP tab descriptors carry windowId at
the extension layer, but ``tab list`` does not print it. When the
owner designates a window and a tab's window cannot be established
from the tool surface, operations fail closed
(``window_identity_unavailable``). Textual listings are not a trusted
window identity channel: titles and URLs are page-controlled. A future
integration needs a structured, fresh, authenticated identity source. See reports/RPT-Z-browser-mcp-20261222.md
for the full provenance/security survey.
"""

from __future__ import annotations

import base64
import functools
import hashlib
import json
import re
import threading
from typing import Protocol

from .contract import (
    AckLost,
    BrowserInfo,
    HostError,
    PreDispatchRefused,
    READBACK_MAX_UTF16_UNITS,
    TabInfo,
    utf16_units,
)
from .mcp_client import McpToolError, McpTransportError

# Provisional site assumptions — mirror of content_adapter.js CONFIG.
# UNVERIFIED against real Arena; pilot must replace/confirm.
DEFAULT_COMPOSER_SELECTORS = (
    "[data-elaria-composer]",
    "textarea[name='message']",
    "form textarea",
    "textarea",
)
DEFAULT_SEND_SELECTORS = ("[data-elaria-send]", "button[type='submit']", "form button")
DEFAULT_MESSAGE_SELECTORS = (
    "[data-elaria-message]",
    "[data-message-id]",
    "[data-message-node-id]",
)
DEFAULT_LOGIN_SELECTORS = ("input[type='password']",)
DEFAULT_STREAMING_SELECTORS = ("[aria-busy='true']", "[data-streaming='true']")
DEFAULT_CONVERSATION_PATH_PATTERN = "/chat/([^/?#]+)"

_CAP_MARKER = re.compile(r"… cut at (\d+) of (\d+) characters")
_ORIGIN_RE = re.compile(r"^https?://[^\s/]+(:\d+)?$")
_KEY_RE = re.compile(r"^[A-Za-z0-9_-]{1,128}$")
_JOB_MARKER_RE = re.compile(r"/\*elaria-job:(.*?)\*/", re.S)


class BrowserToolClient(Protocol):
    """The slice of McpClient this host needs (fakeable in tests)."""

    def call_browser(self, commands: str, *, timeout: float | None = None) -> str: ...


def _quote(text: str) -> str:
    """Quote one argument for the Browser MCP command DSL.

    The DSL parser (commands/parser.ts) supports the escapes \\\\, \\",
    \\n and \\t in double-quoted strings; everything else is literal.
    """
    escaped = (
        text.replace("\\", "\\\\")
        .replace('"', '\\"')
        .replace("\n", "\\n")
        .replace("\t", "\\t")
    )
    return '"' + escaped + '"'


def _js_job(job: dict) -> str:
    return "/*elaria-job:" + json.dumps(job, separators=(",", ":"), ensure_ascii=False) + "*/"


def _is_int(value: object) -> bool:
    return type(value) is int


def _str_or_none(value: object) -> str | None:
    return value if isinstance(value, str) else None


def _origin_and_key(
    url: str | None, *, truncated: bool, path_pattern: str
) -> tuple[str | None, str | None]:
    """Derive (origin, conversation_key) only where the URL proves them.

    Origin: scheme://authority at the very start. When the URL was
    truncated by the listing surface, the authority counts as proven
    only if a path delimiter survived after it (otherwise the cut may
    have landed inside the authority). Conversation key: from the
    adapter's path pattern, only for untruncated URLs — a truncated
    path can cut a key in half, and a half key must never sync.
    """
    origin: str | None = None
    key: str | None = None
    if not isinstance(url, str) or not url:
        return None, None
    m = re.match(r"^(https?)://([^/?#\s]+)", url)
    if m:
        authority = m.group(2)
        if "@" in authority:  # userinfo is not part of an origin
            authority = authority.rsplit("@", 1)[-1]
        proven = True
        if truncated:
            rest = url[m.end():]
            proven = bool(rest) and rest[0] in "/?#"
        if proven and authority:
            origin = f"{m.group(1)}://{authority}"
    if not truncated:
        try:
            km = re.search(path_pattern, url)
        except re.error:
            km = None
        if km and km.groups():
            cand = km.group(1)
            key = cand if isinstance(cand, str) and cand else None
    return origin, key



def _serialized_operation(method):
    """Keep selected-tab operations atomic across threads sharing this host.

    Stop intentionally does not take this lock, so it can latch while a
    browser operation is blocked; sends recheck the latch before clicking.
    """
    @functools.wraps(method)
    def wrapped(self, *args, **kwargs):
        with self._operation_lock:
            return method(self, *args, **kwargs)
    return wrapped


class BrowserMcpHost:
    """BrowserHost + TabManagingHost over a Browser MCP client."""

    def __init__(
        self,
        client: BrowserToolClient,
        *,
        composer_selectors: tuple[str, ...] = DEFAULT_COMPOSER_SELECTORS,
        send_selectors: tuple[str, ...] = DEFAULT_SEND_SELECTORS,
        message_selectors: tuple[str, ...] = DEFAULT_MESSAGE_SELECTORS,
        login_selectors: tuple[str, ...] = DEFAULT_LOGIN_SELECTORS,
        streaming_selectors: tuple[str, ...] = DEFAULT_STREAMING_SELECTORS,
        conversation_path_pattern: str = DEFAULT_CONVERSATION_PATH_PATTERN,
        role_attr: str = "data-speaker",
        complete_attr: str = "data-complete",
        truncated_attr: str = "data-truncated",
        stable_id_attr: str = "data-message-id",
        slice_code_points: int = 512,
        meta_page: int = 50,
        readback_max_units: int = READBACK_MAX_UTF16_UNITS,
    ) -> None:
        self._client = client
        self._operation_lock = threading.RLock()
        self._composer_selectors = tuple(composer_selectors)
        self._send_selectors = tuple(send_selectors)
        self._message_selectors = tuple(message_selectors)
        self._login_selectors = tuple(login_selectors)
        self._streaming_selectors = tuple(streaming_selectors)
        self._conversation_path_pattern = conversation_path_pattern
        self._role_attr = role_attr
        self._complete_attr = complete_attr
        self._truncated_attr = truncated_attr
        self._stable_id_attr = stable_id_attr
        self._slice_code_points = max(1, slice_code_points)
        self._meta_page = max(1, meta_page)
        self._readback_max_units = readback_max_units
        self._stopped_sessions: set[str] = set()
        self._tab_sessions: dict[int, str] = {}
        self._designated_window: int | None = None

    # -- error mapping -----------------------------------------------------

    @staticmethod
    def _map_reason(message: str) -> str:
        lowered = message.lower()
        if "paused browser mcp" in lowered or "click resume" in lowered:
            return "browser_paused"
        if "click allow" in lowered or "pairing" in lowered:
            return "pairing_required"
        if "no tab" in lowered or "tab closed" in lowered or "isn't one you opened" in lowered:
            return "tab_closed"
        if "disconnected from browser mcp" in lowered:
            return "browser_disconnected"
        if "no browser" in lowered:
            return "browser_unknown"
        return "mcp_tool_error"

    def _call(self, commands: str, *, timeout: float | None = None) -> str:
        try:
            return self._client.call_browser(commands, timeout=timeout)
        except McpToolError as exc:
            raise HostError(self._map_reason(exc.message)) from exc
        except McpTransportError as exc:
            raise HostError("mcp_unavailable") from exc

    # -- eval plumbing -------------------------------------------------------

    # -- upstream engine framing ---------------------------------------------
    #
    # The pinned Browser MCP engine frames every call's text output as:
    #   ✓ <echo>[ — <notes>]          one status line per step
    #   <printed lines...>            the step's own output
    #   Page: <url> — "<title>"       trailer, only when the call failed
    #                                 or the tab/url/title changed
    #   ⏸ The debugger is paused...  optional trailing notice
    # Failures arrive as tool errors (isError) whose text carries
    # `✗ step N: <echo> — <message>` plus `Step(s) X–Y not run` lines.
    # Parsing is structural (status line first, trailers last), never
    # fixed-character stripping: a payload can never masquerade as
    # framing because eval payloads are single-line compact JSON.

    def _step_lines(self, out: str) -> tuple[str, list[str]]:
        """Split one engine response into (echo line, printed lines).

        Raises HostError on any shape that is not exactly one leading
        ✓ status line plus optional Page/⏸ trailers — fail closed
        rather than guessing where the payload starts.
        """
        lines = out.split("\n")
        if lines and lines[-1].startswith("⏸ "):
            lines.pop()
        if lines and lines[-1].startswith("Page: "):
            lines.pop()
        if not lines:
            raise HostError("mcp_eval_unparseable")
        first = lines[0]
        if first.startswith("✗"):
            raise HostError(self._map_reason(out))
        if not first.startswith("✓ "):
            raise HostError("mcp_eval_unparseable")
        printed = lines[1:]
        for line in printed:
            if line.startswith("✓ ") or line.startswith("✗ "):
                raise HostError("mcp_eval_unparseable")
        return first, printed

    def _eval(self, job: dict) -> object:
        js = self._build_js(job)
        out = self._call(f"eval {_quote(js)} --max 75000")
        if _CAP_MARKER.search(out):
            raise HostError("mcp_output_truncated")
        _echo, printed = self._step_lines(out)
        try:
            return json.loads("\n".join(printed))
        except ValueError as exc:
            raise HostError("mcp_eval_unparseable") from exc

    def _eval_on_tab(self, tab_id: int, job: dict) -> object:
        self._select(tab_id)
        return self._eval(job)

    def _build_js(self, job: dict) -> str:
        op = job.get("op")
        marker = _js_job(job)
        cfg = (
            f"const COMPOSERS={json.dumps(self._composer_selectors)};"
            f"const SENDS={json.dumps(self._send_selectors)};"
            f"const MSGS={json.dumps(self._message_selectors)};"
            f"const LOGIN={json.dumps(self._login_selectors)};"
            f"const STREAMING={json.dumps(self._streaming_selectors)};"
        )
        prelude = (
            "function firstIdx(sels){for(let i=0;i<sels.length;i++){"
            "if(document.querySelector(sels[i]))return i;}return -1;}"
            "function pageInstanceId(){const r=document.documentElement;"
            "let v=r.getAttribute('data-elaria-page-instance');"
            "if(!v){v='page-'+Date.now().toString(36)+'-'+Math.floor(Math.random()*1e9).toString(36);"
            "try{r.setAttribute('data-elaria-page-instance',v);}catch(e){}}return v;}"
            "function convKey(){const c=[];"
            "const a=document.querySelector('[data-conversation-id]');"
            "if(a)c.push(a.getAttribute('data-conversation-id'));"
            "const l=document.querySelector(\"link[rel='canonical']\");"
            "if(l)c.push(l.getAttribute('href'));c.push(location.pathname||'');"
            f"for(const x of c){{if(!x)continue;const m=String(x).match(new RegExp({json.dumps(self._conversation_path_pattern)}));"
            "if(m&&/^[A-Za-z0-9_-]{1,128}$/.test(m[1]))return m[1];"
            "if(/^[A-Za-z0-9_-]{1,128}$/.test(String(x)))return String(x);}return null;}"
            "function valueOf(el){return ('value' in el)?String(el.value??''):String(el.textContent??'');}"
            "function digestOf(text){let h=0x811c9dc5;for(let i=0;i<text.length;i++){"
            "h^=text.charCodeAt(i);h=Math.imul(h,0x01000193)>>>0;}"
            "return ('0000000'+h.toString(16)).slice(-8);}"
            "function messageNodes(){for(const s of MSGS){const n=[...document.querySelectorAll(s)];"
            "if(n.length>0)return n;}return [];}"
            "function composerEl(idx){const list=(idx>=0&&idx<COMPOSERS.length)?[COMPOSERS[idx]]:COMPOSERS;"
            "for(const s of list){const el=document.querySelector(s);if(el)return el;}return null;}"
        )
        if op == "probe":
            return (
                "() => {\n" + marker + "\n" + cfg + prelude
                + "const ci=firstIdx(COMPOSERS);const si=firstIdx(SENDS);"
                "const cel=ci>=0?document.querySelector(COMPOSERS[ci]):null;"
                "let cempty=null,cunits=null,ckind=null;"
                "if(cel){const v=valueOf(cel);cunits=v.length;cempty=v.length===0;"
                "ckind=cel.tagName==='TEXTAREA'?'textarea':cel.tagName==='INPUT'?'input':(cel.isContentEditable?'contenteditable':'other');}"
                "let msgCount=0;for(const s of MSGS){const n=document.querySelectorAll(s).length;if(n>0){msgCount=n;break;}}"
                "return {origin:location.origin,url:location.href,conversationKey:convKey(),"
                "pageInstanceId:pageInstanceId(),"
                "loginWall:LOGIN.some(s=>document.querySelector(s)!==null),"
                "composerPresent:ci>=0,composerIndex:ci,composerEmpty:cempty,composerUnits:cunits,"
                "composerKind:ckind,composerCount:COMPOSERS.filter(s=>document.querySelector(s)).length,"
                "sendPresent:si>=0,sendIndex:si,sendCount:SENDS.filter(s=>document.querySelector(s)).length,"
                "pageStreaming:STREAMING.some(s=>document.querySelector(s)!==null),"
                "messageNodeCount:msgCount};}"
            )
        if op == "identity":
            return (
                "() => {\n" + marker + "\n" + cfg + prelude
                + "const ci=firstIdx(COMPOSERS);const si=firstIdx(SENDS);"
                "const cel=ci>=0?document.querySelector(COMPOSERS[ci]):null;"
                "return {origin:location.origin,url:location.href,conversationKey:convKey(),"
                "pageInstanceId:pageInstanceId(),composerPresent:ci>=0,composerIndex:ci,"
                "composerUnits:cel?valueOf(cel).length:null,"
                "sendPresent:si>=0,sendIndex:si};}"
            )
        if op == "origin":
            return "() => {\n" + marker + "\nreturn location.origin;}"
        if op == "url":
            return "() => {\n" + marker + "\nreturn location.href;}"
        if op == "rows_meta":
            start = int(job["start"])
            count = int(job["count"])
            return (
                "() => {\n" + marker + "\n" + cfg + prelude
                + f"const START={start};const COUNT={count};"
                f"const ROLE_ATTR={json.dumps(self._role_attr)};"
                f"const COMPLETE_ATTR={json.dumps(self._complete_attr)};"
                f"const TRUNC_ATTR={json.dumps(self._truncated_attr)};"
                f"const STABLE_ATTR={json.dumps(self._stable_id_attr)};"
                "const nodes=messageNodes();"
                "const busy=STREAMING.some(s=>document.querySelector(s)!==null);"
                "const rows=nodes.slice(START,START+COUNT).map(el=>{"
                "const raw=el.getAttribute(ROLE_ATTR);"
                "const role=raw==='assistant'?'assistant':(raw==='owner'||raw==='user')?'own':null;"
                "const markerA=el.getAttribute(COMPLETE_ATTR);"
                "const nodeBusy=el.getAttribute('aria-busy')==='true'||el.getAttribute('data-streaming')==='true';"
                "let cs=(markerA==='true'&&!nodeBusy)?'complete':(markerA==='false'||nodeBusy)?'streaming':'unknown';"
                "if(busy&&cs==='complete')cs='streaming';"
                "const text=String(el.textContent??'');const cps=[...text];"
                "return {messageId:el.getAttribute(STABLE_ATTR),role,roleVerified:role!==null,"
                "completionState:cs,truncatedAttr:el.getAttribute(TRUNC_ATTR)==='true',"
                "totalCp:cps.length,totalUnits:text.length,digest:digestOf(text),"
                "totalBytes:new TextEncoder().encode(text).length};});"
                "return {total:nodes.length,pageStreaming:busy,rows};}"
            )
        if op == "row_slice":
            index = int(job["index"])
            cp_start = int(job["cpStart"])
            cp_end = int(job["cpEnd"])
            return (
                "() => {\n" + marker + "\n" + cfg + prelude
                + f"const INDEX={index};const CPS={cp_start};const CPE={cp_end};"
                "const nodes=messageNodes();const el=nodes[INDEX];"
                "if(!el)return {missing:true};"
                "const text=String(el.textContent??'');const cps=[...text];"
                "const slice=cps.slice(CPS,CPE).join('');"
                "const bytes=new TextEncoder().encode(slice);"
                "let bin='';for(let i=0;i<bytes.length;i+=8192){"
                "bin+=String.fromCharCode.apply(null,bytes.subarray(i,i+8192));}"
                "return {missing:false,totalCp:cps.length,totalUnits:text.length,digest:digestOf(text),"
                "totalBytes:new TextEncoder().encode(text).length,"
                f"b64:btoa(bin),cpCount:Math.min(CPE,cps.length)-Math.min(CPS,cps.length)}};"
            )
        if op == "stage_draft":
            text_json = json.dumps(job["text"], ensure_ascii=False)
            return (
                "() => {\n" + marker + "\n" + cfg + prelude
                + f"const TEXT={text_json};const INDEX={int(job['index'])};"
                "const el=composerEl(INDEX);if(!el)return {present:false};"
                "if(valueOf(el).length!==0)return {present:true,nonempty:true};"
                "let ok=false;"
                "if(el.tagName==='TEXTAREA'||el.tagName==='INPUT'){"
                "const proto=el.tagName==='TEXTAREA'?HTMLTextAreaElement.prototype:HTMLInputElement.prototype;"
                "const desc=Object.getOwnPropertyDescriptor(proto,'value');"
                "if(desc&&desc.set)desc.set.call(el,TEXT);else el.value=TEXT;"
                "el.dispatchEvent(new Event('input',{bubbles:true}));"
                "el.dispatchEvent(new Event('change',{bubbles:true}));ok=true;}"
                "else if(el.isContentEditable){el.focus();"
                "document.execCommand('selectAll',false,null);"
                "ok=document.execCommand('insertText',false,TEXT);}"
                "return {present:true,staged:ok,units:valueOf(el).length};}"
            )
        if op == "verify_staged":
            return (
                "async () => {\n" + marker + "\n" + cfg + prelude
                + f"const INDEX={int(job['index'])};"
                "const el=composerEl(INDEX);if(!el)return {present:false};"
                "const text=valueOf(el);"
                "const digest=await crypto.subtle.digest('SHA-256',new TextEncoder().encode(text));"
                "const hex=[...new Uint8Array(digest)].map(b=>b.toString(16).padStart(2,'0')).join('');"
                "return {present:true,units:text.length,sha256:hex};}"
            )
        raise HostError("mcp_unknown_job")

    # -- guards --------------------------------------------------------------

    @staticmethod
    def _check_tab_id(tab_id: object) -> int:
        if not _is_int(tab_id) or tab_id < 0:
            raise HostError("invalid_tab_id")
        return tab_id  # type: ignore[return-value]

    def _check_latch(self, tab_id: int) -> None:
        session = self._tab_sessions.get(tab_id)
        if session is not None and session in self._stopped_sessions:
            raise HostError("session_stopped")

    def _check_window(self, tab_id: int) -> None:
        if self._designated_window is None:
            return
        # The pinned MCP's textual tab list exposes no authoritative
        # window ID. Never infer one from page-controlled title/URL text
        # or reuse a cached value after a tab may have moved.
        raise HostError("window_identity_unavailable")

    def _select(self, tab_id: int) -> None:
        self._check_tab_id(tab_id)
        self._call(f"tab select {tab_id}")

    def _tab_op(self, tab_id: int, job: dict) -> object:
        self._check_latch(tab_id)
        self._check_window(tab_id)
        self._select(tab_id)
        return self._eval(job)

    # -- BrowserHost surface -------------------------------------------------

    @_serialized_operation
    def probe(self, tab_id: int) -> dict:
        self._check_tab_id(tab_id)
        obj = self._tab_op(tab_id, {"op": "probe"})
        if not isinstance(obj, dict):
            raise HostError("mcp_eval_unparseable")
        origin = _str_or_none(obj.get("origin"))
        if origin is not None and not _ORIGIN_RE.match(origin):
            origin = None
        page_instance = _str_or_none(obj.get("pageInstanceId")) or ""
        kind = obj.get("composerKind")
        return {
            "origin": origin,
            "conversationKey": _str_or_none(obj.get("conversationKey")),
            "pageInstanceId": page_instance,
            "loginWall": obj.get("loginWall") if type(obj.get("loginWall")) is bool else None,
            "composerPresent": obj.get("composerPresent") is True,
            "composerEmpty": obj.get("composerEmpty") if type(obj.get("composerEmpty")) is bool else None,
            "composerKind": kind if kind in ("textarea", "input", "contenteditable", "other") else None,
            "composerCount": obj.get("composerCount") if _is_int(obj.get("composerCount")) else 0,
            "sendPresent": obj.get("sendPresent") is True,
            "sendCount": obj.get("sendCount") if _is_int(obj.get("sendCount")) else 0,
            "streaming": obj.get("pageStreaming") is True,
            "pageStreaming": obj.get("pageStreaming") is True,
            "lastNodeId": None,
            "manualOwnSends": None,
            "messageNodeCount": obj.get("messageNodeCount") if _is_int(obj.get("messageNodeCount")) else 0,
        }

    @_serialized_operation
    def tab_origin(self, tab_id: int) -> str | None:
        self._check_tab_id(tab_id)
        origin = self._tab_op(tab_id, {"op": "origin"})
        if not isinstance(origin, str) or not _ORIGIN_RE.match(origin):
            return None
        return origin

    @_serialized_operation
    def read_messages(self, tab_id: int, after_node_id: int, limit: int) -> list[dict]:
        self._check_tab_id(tab_id)
        if not _is_int(after_node_id) or after_node_id < 0 or not _is_int(limit) or limit < 1:
            raise HostError("invalid_read_window")
        limit = min(limit, 1000)
        metas: list[dict] = []
        page_streaming = False
        start = 0
        while True:
            obj = self._tab_op(
                tab_id, {"op": "rows_meta", "start": start, "count": self._meta_page}
            )
            if not isinstance(obj, dict) or not isinstance(obj.get("rows"), list):
                raise HostError("mcp_read_failed")
            total = obj.get("total")
            if not _is_int(total) or total < 0 or total > 100_000:
                raise HostError("mcp_read_failed")
            page_streaming = obj.get("pageStreaming") is True
            rows = obj["rows"]
            metas.extend(r for r in rows if isinstance(r, dict))
            if len(metas) >= total or not rows:
                break
            start += len(rows)
        out: list[dict] = []
        for idx in range(after_node_id, min(after_node_id + limit, len(metas))):
            meta = metas[idx]
            text, truncated = self._fetch_row_text(tab_id, idx, meta)
            message_id = meta.get("messageId")
            message_id = message_id if isinstance(message_id, str) and message_id else None
            role = meta.get("role")
            role = role if role in ("assistant", "own") else None
            completion = meta.get("completionState")
            completion = completion if completion in ("complete", "streaming", "unknown") else "unknown"
            out.append(
                {
                    "nodeId": idx + 1,
                    "messageId": message_id,
                    "identityStable": message_id is not None,
                    "role": role,
                    "roleVerified": meta.get("roleVerified") is True and role is not None,
                    "text": text,
                    "truncated": truncated,
                    "complete": completion == "complete",
                    "completionState": completion,
                    "pageStreaming": page_streaming,
                }
            )
        return out

    def _fetch_row_text(self, tab_id: int, index: int, meta: dict) -> tuple[str, bool]:
        total_cp = meta.get("totalCp")
        total_units = meta.get("totalUnits")
        total_bytes = meta.get("totalBytes")
        if not (_is_int(total_cp) and _is_int(total_units) and _is_int(total_bytes)):
            return "", True
        meta_digest = meta.get("digest")
        if not (
            isinstance(meta_digest, str) and re.fullmatch(r"[0-9a-f]{8}", meta_digest)
        ):
            return "", True  # no integrity digest: cannot prove stability
        if meta.get("truncatedAttr") is True or total_units > self._readback_max_units:
            return "", True
        if total_cp == 0:
            return "", False
        chunks: list[bytes] = []
        cp_start = 0
        while cp_start < total_cp:
            cp_end = min(cp_start + self._slice_code_points, total_cp)
            try:
                obj = self._tab_op(
                    tab_id,
                    {"op": "row_slice", "index": index, "cpStart": cp_start, "cpEnd": cp_end},
                )
            except HostError as exc:
                if exc.reason in ("mcp_output_truncated", "mcp_eval_unparseable"):
                    return "", True  # capped/garbled slice: truncated row
                raise
            if not isinstance(obj, dict) or obj.get("missing") is True:
                return "", True
            if (
                obj.get("totalCp") != total_cp
                or obj.get("totalUnits") != total_units
                or obj.get("totalBytes") != total_bytes
                or obj.get("digest") != meta_digest
                or not _is_int(obj.get("cpCount"))
            ):
                return "", True  # mutated mid-read: fail closed
            try:
                raw = base64.b64decode(obj.get("b64") or "", validate=True)
            except Exception:
                return "", True
            chunks.append(raw)
            cp_start = cp_end
        blob = b"".join(chunks)
        if len(blob) != total_bytes:
            return "", True
        try:
            text = blob.decode("utf-8")
        except UnicodeDecodeError:
            return "", True
        if len(list(text)) != total_cp or utf16_units(text) != total_units:
            return "", True
        return text, False

    @_serialized_operation
    def compose_and_send(
        self, tab_id: int, text: str, attempt_id: str, identity: dict
    ) -> dict:
        self._check_tab_id(tab_id)
        expected_units = utf16_units(text)
        expected_sha = hashlib.sha256(text.encode("utf-8")).hexdigest()
        try:
            self._check_latch(tab_id)
            ident = self._tab_op(tab_id, {"op": "identity"})
            if not isinstance(ident, dict):
                raise PreDispatchRefused("identity_changed")
            if (
                ident.get("origin") != identity.get("origin")
                or ident.get("conversationKey") != identity.get("conversationKey")
                or ident.get("pageInstanceId") != identity.get("pageInstanceId")
            ):
                raise PreDispatchRefused("identity_changed")
            composer_index = ident.get("composerIndex")
            send_index = ident.get("sendIndex")
            if not (_is_int(composer_index) and composer_index >= 0):
                raise PreDispatchRefused("composer_missing")
            if not (
                _is_int(send_index) and 0 <= send_index < len(self._send_selectors)
            ):
                raise PreDispatchRefused("send_missing")
            staged = self._tab_op(
                tab_id, {"op": "stage_draft", "index": composer_index, "text": text}
            )
            if not isinstance(staged, dict) or staged.get("present") is not True:
                raise PreDispatchRefused("composer_missing")
            if staged.get("nonempty") is True:
                raise PreDispatchRefused("composer_not_empty")
            if staged.get("staged") is not True:
                raise PreDispatchRefused("stage_failed")
            verified = self._tab_op(
                tab_id, {"op": "verify_staged", "index": composer_index}
            )
            if (
                not isinstance(verified, dict)
                or verified.get("present") is not True
                or verified.get("units") != expected_units
                or verified.get("sha256") != expected_sha
            ):
                raise PreDispatchRefused("draft_mismatch")
            self._check_latch(tab_id)
            self._check_window(tab_id)
        except PreDispatchRefused:
            raise
        except HostError as exc:
            # Everything above is provably pre-click: certain not-sent.
            raise PreDispatchRefused(exc.reason) from exc
        # Click stage: ANY failure is ambiguous about dispatch.
        send_selector = self._send_selectors[send_index]
        try:
            self._call(f"click {_quote(send_selector)}")
        except Exception as exc:
            raise AckLost("send_outcome_unknown") from exc
        return {"clicked": True, "reason": "ok"}

    @_serialized_operation
    def register_binding(self, binding: dict) -> None:
        tab_id = binding.get("tabId", binding.get("tab_id"))
        session_id = binding.get("sessionId", binding.get("session_id"))
        if _is_int(tab_id):
            self._check_window(tab_id)
            if isinstance(session_id, str):
                if session_id in self._stopped_sessions:
                    raise HostError("session_stopped")
                prior = self._tab_sessions.get(tab_id)
                if prior is not None and prior != session_id and prior not in self._stopped_sessions:
                    raise HostError("tab_already_bound")
                self._tab_sessions[tab_id] = session_id

    def stop_session(self, session_id: str) -> None:
        self._stopped_sessions.add(session_id)

    # -- TabManagingHost surface ----------------------------------------------

    @property
    def designated_window(self) -> int | None:
        return self._designated_window

    @_serialized_operation
    def designate_window(self, window_id: int | None) -> None:
        if window_id is not None and (not _is_int(window_id) or window_id < 0):
            raise HostError("invalid_window_id")
        self._designated_window = window_id

    @_serialized_operation
    def list_tabs(self) -> list[TabInfo]:
        out = self._call("tab list")
        _echo, printed = self._step_lines(out)
        tabs: list[TabInfo] = []
        for line in printed:
            info = self._parse_tab_line(line)
            if info is not None:
                tabs.append(info)
        return tabs

    def _parse_tab_line(self, line: str) -> TabInfo | None:
        # Engine format: `* 123 [label] "title" — url (yours, active)`
        m = re.match(r"^([* ]) (\d+)(?: \[([^\]]+)\])? ", line)
        if not m:
            return None
        selected = m.group(1) == "*"
        tab_id = int(m.group(2))
        browser_label = m.group(3)
        rest = line[m.end():]
        title: str | None = None
        if rest.startswith('"'):
            try:
                title, end = json.JSONDecoder().raw_decode(rest)
                rest = rest[end:]
            except ValueError:
                title = None
        rest = rest.strip()
        if rest.startswith("—"):
            rest = rest[1:].strip()
        marks: list[str] = []
        window_id: int | None = None
        mm = re.search(r"\(([^)]*)\)\s*$", rest)
        if mm:
            mark_text = mm.group(1)
            marks = [w for w in ("yours", "active") if w in mark_text]
            rest = rest[: mm.start()].strip()
        url = rest or None
        url_truncated = bool(url and len(url) >= 120)
        origin, conv_key = _origin_and_key(
            url, truncated=url_truncated, path_pattern=self._conversation_path_pattern
        )
        return TabInfo(
            tab_id=tab_id,
            url=url,
            url_truncated=url_truncated,
            origin=origin,
            conversation_key=conv_key,
            title=title if isinstance(title, str) else None,
            window_id=window_id,
            window_known=window_id is not None,
            browser_label=browser_label,
            active="active" in marks,
            selected=selected,
            yours="yours" in marks,
        )

    @_serialized_operation
    def list_browsers(self) -> list[BrowserInfo]:
        out = self._call("browser list")
        _echo, printed = self._step_lines(out)
        infos: list[BrowserInfo] = []
        for line in printed:
            m = re.match(r"^([* ]) (\S+) ", line)
            if not m:
                continue
            rest = line[m.end():]
            label: str | None = None
            if rest.startswith('"'):
                try:
                    label, end = json.JSONDecoder().raw_decode(rest)
                    rest = rest[end:]
                except ValueError:
                    pass
            status = rest.strip()
            if status.startswith("—"):
                status = status[1:].strip()
            tabs_m = re.search(r"(\d+) tabs?\b", status)
            infos.append(
                BrowserInfo(
                    browser_id=m.group(2),
                    label=label if isinstance(label, str) else None,
                    connected="disconnected" not in status,
                    pairing_pending="waiting for Allow" in status,
                    paused=("paused" in status)
                    or ("waiting for Allow" in status),
                    tab_count=int(tabs_m.group(1)) if tabs_m else None,
                    is_target=m.group(1) == "*",
                )
            )
        return infos

    @_serialized_operation
    def open_tab(self, url: str | None = None, *, browser: str | None = None) -> TabInfo:
        commands = "tab new"
        if url is not None:
            if not re.match(r"^https?://", url) or len(url) > 8192:
                raise HostError("invalid_url")
            commands += f" {_quote(url)}"
        if browser is not None:
            commands += f" --browser {_quote(browser)}"
        out = self._call(commands)
        # Real engine: `tab new` prints nothing; the new id rides in the
        # ✓ line's first note (`— tab 123` / `— tab 123 in Chrome`),
        # followed by a Page trailer (the current tab changed). Parse
        # only that note slot — never the echoed command, whose URL
        # could itself contain the words "tab <n>".
        echo, _printed = self._step_lines(out)
        m = re.search(r"— tab (\d+)(?: in [^;]*)?(?:;|$)", echo)
        if not m:
            raise HostError("tab_open_unparseable")
        tab_id = int(m.group(1))
        self._select(tab_id)
        exact_url = self._eval({"op": "url"})
        title_obj = None
        for info in self.list_tabs():
            if info.tab_id == tab_id:
                title_obj = info
                break
        exact = exact_url if isinstance(exact_url, str) else None
        origin, conv_key = _origin_and_key(
            exact, truncated=False, path_pattern=self._conversation_path_pattern
        )
        return TabInfo(
            tab_id=tab_id,
            url=exact,
            url_truncated=False,
            origin=origin,
            conversation_key=conv_key,
            title=title_obj.title if title_obj else None,
            window_id=title_obj.window_id if title_obj else None,
            window_known=bool(title_obj and title_obj.window_known),
            browser_label=title_obj.browser_label if title_obj else None,
            active=True,
            selected=True,
            yours=True,
        )

    @_serialized_operation
    def select_tab(self, tab_id: int) -> None:
        self._select(tab_id)

    def close(self) -> None:
        """Close the underlying MCP client transport (daemon shutdown)."""
        close = getattr(self._client, "close", None)
        if callable(close):
            close()

    @_serialized_operation
    def close_tab(self, tab_id: int) -> None:
        """Close a tab this session opened (engine-enforced: tabs the
        session did not open stay open and the call errors)."""
        self._check_tab_id(tab_id)
        self._call(f"tab close {tab_id}")
        self._tab_sessions.pop(tab_id, None)
