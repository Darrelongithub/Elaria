"""Browser-link contract types and caps (issue #223, Phase 2).

The coordinator-side transport (see ``transport.py``) implements the
protocol proposed for O in #222 and the canonical public row schema
(owner review bundle v1, confirmed on PR #228 against O's final
``OwnerScopedRelay._valid_row``): every read row carries ``node_id``
(cursor only), ``message_id`` (stable or None), ``text``, ``speaker``
(``assistant``/``owner``/``user``/None), ``metadata_verified``,
``identity_stable``, ``completion_state``
(``complete``/``streaming``/``unknown``), a consistent ``complete``
bool, ``state`` (``ready``/``streaming``), ``truncated`` and
``relay_echo``. The page adapter may use internal role vocabulary; the
transport normalizes at its boundary. Missing, ambiguous or
contradictory evidence is reported as unverified/unknown - nothing
defaults any field to verified, completion requires positive
evidence, and cursor ids are pagination evidence only, never identity
proof. Unknown completion fails closed (metadata unverified);
known-streaming rows wait.
"""

from __future__ import annotations

import hashlib
import json
import math
import re
import time
from dataclasses import dataclass
from enum import Enum
from typing import Protocol

PORTION_CHARS = 2000  # one composed draft/message portion
MAX_TOTAL_CHARS = 200_000  # explicit resource bound per logical message
MAX_READ_BATCH = 50
# Read rows longer than this (code points) are marked truncated and can
# never confirm a send. Aligned with MAX_TOTAL_CHARS so a verified
# single draft of ANY sendable size remains confirmable; the adapter
# separately hard-caps readback *text* at READBACK_MAX_UTF16_UNITS
# UTF-16 code units (JS string length), beyond which rows are
# truncated evidence. A send whose worst-case UTF-16 length exceeds
# the readback cap refuses BEFORE dispatch (see transport.send).
MAX_MESSAGE_CHARS = 200_000
READBACK_MAX_UTF16_UNITS = 1_000_000


def utf16_units(text: str) -> int:
    """Length in UTF-16 code units (JS `.length`), for readback caps."""
    return sum(2 if ord(ch) > 0xFFFF else 1 for ch in text)
MAX_TTL_SECONDS = 8 * 3600
MAX_DEADLINE_SECONDS = 60.0
POLL_INTERVAL_SECONDS = 0.5
AUDIT_RING = 200

_CONVERSATION_KEY = re.compile(r"[A-Za-z0-9_-]{1,128}\Z")
_REASON = re.compile(r"[a-z][a-z0-9_]{0,63}\Z")
_ATTEMPT_ID = re.compile(r"[A-Za-z0-9_-]{1,128}\Z")


def text_hash(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def check_seconds(value, *, name: str, maximum: float) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise TypeError(f"{name} must be a number")
    number = float(value)
    if math.isnan(number) or math.isinf(number) or number <= 0 or number > maximum:
        raise ValueError(f"{name} outside allowed range (0, {maximum}]")
    return number


def check_reason(reason: str) -> str:
    if not isinstance(reason, str) or not _REASON.fullmatch(reason):
        raise ValueError("reason must be a short snake_case atom")
    return reason


def check_attempt_id(attempt_id: str) -> str:
    if not isinstance(attempt_id, str) or not _ATTEMPT_ID.fullmatch(attempt_id):
        raise ValueError("attempt_id must be a bounded atom")
    return attempt_id


def valid_conversation_key(key) -> bool:
    return isinstance(key, str) and bool(_CONVERSATION_KEY.fullmatch(key))


def validate_text(text) -> str | None:
    """Whole logical message: wholly-empty is rejected here, once."""
    if not isinstance(text, str) or not text.strip():
        return "text_rejected"
    if len(text) > MAX_TOTAL_CHARS:
        return "text_too_long"
    for ch in text:
        code = ord(ch)
        if code == 0x7F or (code < 0x20 and ch not in "\n\t") or 0x80 <= code <= 0x9F:
            return "text_rejected"
    return None


def check_single_draft_capacity(value) -> int:
    """Validate a VERIFIED single-draft capacity claim (pilot evidence).

    This is the measured maximum characters the real composer accepted
    in ONE exact-verified draft during the owner-supervised draft
    drill (see pilot.py). It is evidence, not a guess: callers may only
    pass it after that drill. Booleans and non-integers are hostile.
    """
    if isinstance(value, bool) or not isinstance(value, int):
        raise TypeError("single_draft_capacity_chars must be an integer")
    if not 1 <= value <= MAX_TOTAL_CHARS:
        raise ValueError("single_draft_capacity_chars outside allowed range")
    return value


def validate_portion(portion, cap: int = PORTION_CHARS) -> str | None:
    """One ordered portion of an already-validated logical message.

    Deliberately NOT strip-based: a whitespace-only portion is exact,
    legitimate content when it is part of a larger message. ``cap``
    defaults to PORTION_CHARS; a single-draft send verified by pilot
    evidence passes its measured capacity instead (one draft, one
    click — never a silent truncation to the cap).
    """
    if not isinstance(portion, str) or len(portion) == 0:
        return "text_rejected"
    if len(portion) > cap:
        return "text_rejected"
    for ch in portion:
        code = ord(ch)
        if code == 0x7F or (code < 0x20 and ch not in "\n\t") or 0x80 <= code <= 0x9F:
            return "text_rejected"
    return None


def split_portions(text: str, cap: int = PORTION_CHARS) -> list[str]:
    """Ordered portions whose concatenation is EXACTLY `text`.

    Deterministic fixed-size code-point slices: every portion except
    the last is exactly `cap` chars, so the portion count is exactly
    ceil(len(text)/cap) (one portion for short text). Python strings
    slice by code point, so astral characters are never halved.
    Nothing is normalized, added, or dropped. This is the single
    bounded ordered split of the O/Z portion-plan contract (see
    ``portion_plan``): dispatch and the coordinator's expected
    receipt count derive from this same deterministic split, so
    they can never disagree on the count.
    """
    if isinstance(cap, bool) or not isinstance(cap, int) or cap < 1:
        raise ValueError("portion cap must be a positive integer")
    return [text[i : i + cap] for i in range(0, len(text), cap)] or [text]


def portion_size(capacity: int | None) -> int:
    """Per-portion size of the shared O/Z portion plan.

    Unknown capacity -> PORTION_CHARS. Known verified capacity ->
    min(capacity, PORTION_CHARS): a portion never exceeds the
    verified per-draft limit NOR the conservative portion size.
    Invalid capacity raises (no silent fallback).
    """
    if capacity is None:
        return PORTION_CHARS
    check_single_draft_capacity(capacity)
    return min(capacity, PORTION_CHARS)


def portion_plan(text: str, capacity: int | None = None) -> list[str]:
    """The single deterministic pre-dispatch portion plan (O/Z contract).

    - A known verified capacity covering the whole text -> ``[text]``
      (one draft, one click).
    - Otherwise ordered fixed-size portions at
      ``portion_size(capacity)`` whose concatenation is EXACTLY
      ``text`` (never truncated).

    ``ScopedTabTransport.send`` dispatches exactly this plan and
    reports ``parts_total == len(plan)``; the coordinator derives
    its expected receipt count from this same function (equivalently
    ceil(len/portion_size), since the split is fixed-size), so plan
    and receipt can never disagree on the count — including texts
    with frequent newlines, which previously split differently.
    """
    if capacity is not None:
        check_single_draft_capacity(capacity)
        if len(text) <= capacity:
            return [text]
    return split_portions(text, cap=portion_size(capacity))


class HostError(Exception):
    """Browser-host failure carrying a snake_case reason atom."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


class AckLost(HostError):
    """The send may have been dispatched but its result was lost."""


class PreDispatchRefused(HostError):
    """The host proved the refusal happened BEFORE any page dispatch.

    The worker returns this only for refusals decided before injection
    (binding/stop-latch validation), where zero page effect is proven.
    Distinct from AckLost (possibly dispatched): a pre-dispatch refusal
    is safe to classify as refused/stopped - it must never be reported
    as UNCERTAIN.
    """


class SendState(Enum):
    CONFIRMED = "confirmed"
    REFUSED = "refused"  # proven pre-dispatch: safe to retry (new intent)
    UNCERTAIN = "uncertain"  # possibly dispatched: NEVER auto-retry
    STOPPED = "stopped"


@dataclass(frozen=True)
class TabBinding:
    binding_id: str
    session_id: str
    tab_id: int
    origin: str
    conversation_key: str
    page_instance_id: str
    expires_at: float


@dataclass(frozen=True)
class BindOutcome:
    ok: bool
    binding: TabBinding | None
    reason: str


@dataclass(frozen=True)
class ReadOutcome:
    ok: bool
    messages: tuple[dict, ...]
    next_cursor: int
    reason: str


@dataclass(frozen=True)
class SendOutcome:
    state: SendState
    reason: str
    attempt_id: str
    message_node_id: int | None = None
    part_index: int = 0
    parts_total: int = 1
    parts_confirmed: int = 0


class Clock(Protocol):
    def now(self) -> float:  # wall epoch seconds (expiry)
        ...

    def monotonic(self) -> float:  # deadline measurement
        ...

    def sleep(self, seconds: float) -> None:
        ...


class RealClock:
    def now(self) -> float:
        return time.time()

    def monotonic(self) -> float:
        return time.monotonic()

    def sleep(self, seconds: float) -> None:
        time.sleep(seconds)


class SessionStorage(Protocol):
    def get(self, key: str):
        ...

    def set(self, key: str, value) -> None:
        ...

    def clear(self) -> None:
        ...


class DictStorage:
    """In-process session storage with a JSON round-trip on write.

    Stands in for chrome.storage.session semantics (survives worker
    restarts within one browser run, JSON-serializable values only).
    The production deployment choice of where the ledger lives is a
    pilot decision (see report); the transport depends only on this
    get/set/clear seam.
    """

    def __init__(self) -> None:
        self._data: dict = {}

    def get(self, key: str):
        return json.loads(json.dumps(self._data.get(key)))

    def set(self, key: str, value) -> None:
        self._data[key] = json.loads(json.dumps(value))

    def clear(self) -> None:
        self._data.clear()


class BrowserHost(Protocol):
    """Privileged browser seam (extension via the native host relay).

    Implementations raise HostError with a snake_case reason on
    platform failure; a lost post-click result raises AckLost. Probe
    dicts use the wire (camelCase) keys produced by the content
    adapter: origin, conversationKey, pageInstanceId, loginWall,
    composerPresent, sendPresent, streaming, pageStreaming,
    lastNodeId, manualOwnSends (int, or None when the site cannot
    supply it), and the pilot read-only observations composerKind
    ("textarea"/"input"/"contenteditable"/"other"/None),
    composerEmpty (True/False/None — emptiness only, never draft
    content), composerCount, sendCount, messageNodeCount. Read rows
    (adapter wire shapes) use: nodeId (cursor
    id, pagination only), messageId (stable DOM id or None),
    identityStable, role ("assistant"/"own"/None), roleVerified,
    text, truncated, complete, completionState
    ("complete"/"streaming"/"unknown"), pageStreaming. The transport
    maps these onto the coordinator row contract documented in this
    module's docstring; unverified evidence stays unverified.

    The read-only site survey (survey.py, adapter ``survey()``) is
    deliberately NOT part of this daemon seam: it is owner-clicked in
    the extension popup on the active tab, before any binding can
    exist, and is never forwarded over the native port. The daemon
    therefore cannot trigger a survey of an unattended tab.

    Long-message evidence contract with O's coordinator (exact,
    coordinated at O f3eaa8f): ``long_message_evidence(binding)``
    returns ``None`` when no live registered evidence exists for
    that binding (absent / fingerprint-mismatched stored or
    presented / expired / session-stopped), else a dict with
    exactly ``binding_id``, ``session_id``, ``tab_id``,
    ``conversation_key``, ``expires_at`` (identity from the trusted
    STORED binding record), ``single_draft_capacity_chars``
    (int in [1, 200_000] or None), and ``continuation_verified``
    (literal bool). The coordinator validates the identity/expiry
    against the destination binding and decides one-draft vs
    verified-continuation from it; absence means the conservative
    2000-char portion default with continuation unverified.
    Registration is per immutable binding via
    ``register_long_message_evidence``; the coordinator never
    registers and never passes evidence kwargs to ``send``.
    There is NO transport-global evidence input: the aggregate
    ``single_draft_max_chars`` / ``continuation_verified``
    properties are read-only diagnostics derived from the live
    registry, are settable by nobody, and are never consulted by
    dispatch — evidence for one destination can never authorize a
    send to another. Dispatch re-checks the registry for the
    actual destination binding and enforces the known capacity
    before EVERY dispatch — even below PORTION_CHARS: over-capacity
    text is portioned at the verified capacity only with explicit
    consent + verified continuation, else refused pre-click; never
    truncated. A one-draft receipt requires ``parts_total == 1``.
    Portion receipts use the single deterministic plan
    ``portion_plan(text, capacity)`` (fixed-size portions at
    ``portion_size(capacity)``; count == ceil(len/size) when
    portioned): dispatch reports ``parts_total == len(plan)`` and
    the coordinator derives its expected count from the same plan
    function, so plan and receipt can never disagree — including
    on frequent-newline texts.
    """

    def probe(self, tab_id: int) -> dict:
        ...

    def tab_origin(self, tab_id: int) -> str | None:
        ...

    def read_messages(self, tab_id: int, after_node_id: int, limit: int) -> list[dict]:
        ...

    def compose_and_send(
        self, tab_id: int, text: str, attempt_id: str, identity: dict
    ) -> dict:
        ...

    def register_binding(self, binding: dict) -> None:
        ...

    def stop_session(self, session_id: str) -> None:
        ...


@dataclass(frozen=True)
class TabInfo:
    """One browser tab reported by a tab-managing host.

    Identity uncertainty is explicit, never guessed: ``url`` may be
    truncated by the reporting tool surface (``url_truncated``), and
    ``window_id`` is ``None`` with ``window_known=False`` when the
    surface does not expose which window a tab is in (Browser MCP's
    ``tab list`` currently does not print it). ``tab_id`` is the
    host's id (for Browser MCP, the daemon's public tab id).
    """

    tab_id: int
    url: str | None
    url_truncated: bool
    title: str | None
    window_id: int | None
    window_known: bool
    browser_label: str | None
    active: bool
    selected: bool
    yours: bool
    # Discovery identity for coordinator auto-sync: derived only when
    # the reported URL proves them (origin from a complete
    # scheme://authority prefix; conversation key only from an
    # untruncated URL). None means unknown — never guessed.
    # ``profile_id`` likewise stays None while no host surface
    # reports a per-tab profile (Browser MCP descriptors do not).
    origin: str | None = None
    conversation_key: str | None = None
    profile_id: str | None = None


@dataclass(frozen=True)
class BrowserInfo:
    """One connected browser profile ("browser" in Browser MCP terms)."""

    browser_id: str
    label: str | None
    connected: bool
    pairing_pending: bool
    paused: bool
    tab_count: int | None
    is_target: bool


class TabManagingHost(Protocol):
    """Optional host capability: tab/window management (Browser MCP).

    The extension fallback host does not implement this; transport
    passthroughs fail closed with ``tab_management_unavailable`` on
    hosts without it, so the legacy path is preserved unchanged.
    Window designation is owner-armed session state: when a window
    is designated, probe/read/compose for tabs in other windows (or
    whose window cannot be established) refuse fail-closed.
    """

    def list_tabs(self) -> list[TabInfo]:
        ...

    def list_browsers(self) -> list[BrowserInfo]:
        ...

    def open_tab(
        self, url: str | None = None, *, browser: str | None = None
    ) -> TabInfo:
        ...

    def select_tab(self, tab_id: int) -> None:
        ...

    def close_tab(self, tab_id: int) -> None:
        """Close a session-opened tab; hosts may refuse others."""
        ...

    def designate_window(self, window_id: int | None) -> None:
        ...
