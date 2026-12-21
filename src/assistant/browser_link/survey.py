"""Read-only site-survey assessment for the owner-supervised pilot.

The extension popup's ``Survey this tab (read-only)`` action (see
``browser/elaria-arena-link/``) produces a metadata-only report from
the active tab: candidate conversation-identity sources, message-node
attribute shapes, composer/send candidates, busy/login markers. It
contains NO message text, NO composer value, and NO raw conversation
key or stable-id values — only lengths and change-detection
fingerprints.

This module is the offline half of that first step. It scrubs any
rogue content fields defensively, then assesses the report into
per-fact statuses. The discipline is strict:

* a survey can establish *candidates* only — the prototype selectors
  are never treated as working on the real site;
* a fact becomes ``owner_confirmed`` only when the owner visually
  confirms the survey matches the page they see;
* the send gate NEVER opens from a survey alone (the supervised
  draft drill in pilot.py is still required), and continuation
  semantics always stay ``unverified`` until observed live.

CLI (run on the owner's laptop, test profile only)::

    python -m assistant.browser_link.survey assess survey.json
    python -m assistant.browser_link.survey assess survey.json \
        --confirm conversation_identity,messages,composer,send_button,completion
    python -m assistant.browser_link.survey compare before.json after-reload.json
"""

from __future__ import annotations

import hashlib
import json
import re
import sys
from pathlib import Path

SURVEY_VERSION = 1
MAX_SURVEY_BYTES = 1_000_000
MAX_NODES = 50
MAX_CANDIDATES = 20
MAX_ATTRS_PER_NODE = 24
MAX_ATTR_STATS = 64
MAX_ATTR_VALUES = 8
MAX_SHORT_STRING = 512

_CONFIRMABLE = frozenset(
    {"conversation_identity", "messages", "composer", "send_button", "completion"}
)


class SurveyError(ValueError):
    """Survey report failed validation; ``reason`` is a snake_case atom."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


# Strict allowlists for the scrub rebuild below. Anything not named
# here does not survive scrubbing — unknown keys at every level are
# DROPPED, never passed through. Verbatim strings survive only when
# they are generic structural vocabulary (route words, enum values,
# element kinds/types); everything else becomes a length+fingerprint
# shape or is dropped. This is deliberately stricter than the adapter:
# a hostile/buggy survey producer cannot smuggle content through.
_STRUCTURAL_ENUM = frozenset(
    {"true", "false", "assistant", "owner", "user", "ai", "human"}
)
_ROUTE_ALLOWLIST = frozenset(
    {"chat", "c", "conversation", "conversations", "new", "share"}
)
_KIND_ALLOWLIST = frozenset({"textarea", "input", "contenteditable", "other"})
_TYPE_ALLOWLIST = frozenset(
    {"text", "search", "submit", "button", "reset", "password"}
)
_SOURCE_ALLOWLIST = frozenset({"data-conversation-id", "canonical", "pathname"})
_ORIGIN_RE = re.compile(r"^https://[a-z0-9.-]+(:[0-9]{1,5})?$")
_PAGE_INSTANCE_RE = re.compile(r"^page-[a-z0-9][a-z0-9-]{0,79}$")
_FP_RE = re.compile(r"^[0-9a-f]{8,64}$")
_TAG_RE = re.compile(r"^[a-z][a-z0-9-]{0,15}$")
_ATTR_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_-]{0,63}$")
_SELECTOR_RE = re.compile(r"^\[[a-zA-Z0-9_=' \-]{1,80}\]$")


def _clean_int(value, cap: int = 10_000_000) -> int | None:
    if type(value) is int and 0 <= value <= cap:
        return value
    return None


def _clean_bool(value) -> bool:
    return value is True


def _clean_fp(value) -> str | None:
    return value if isinstance(value, str) and _FP_RE.fullmatch(value) else None


def _clean_tag(value) -> str:
    return value if isinstance(value, str) and _TAG_RE.fullmatch(value) else "other"


def _clean_attr_entry(entry) -> dict | None:
    if not isinstance(entry, dict):
        return None
    name = entry.get("name")
    if not isinstance(name, str) or not _ATTR_RE.fullmatch(name):
        return None
    out: dict = {"name": name}
    enum_value = entry.get("enumValue")
    if isinstance(enum_value, str) and enum_value in _STRUCTURAL_ENUM:
        out["enumValue"] = enum_value
    length = _clean_int(entry.get("length"))
    if length is not None:
        out["length"] = length
    fp = _clean_fp(entry.get("fingerprint"))
    if fp is not None:
        out["fingerprint"] = fp
    return out


def _clean_path_template(value) -> str | None:
    if not isinstance(value, str) or len(value) > MAX_SHORT_STRING:
        return None
    parts = []
    for segment in value.split("/"):
        if segment == "" or segment in ("<conversationKey>", "<segment>"):
            parts.append(segment)
        elif segment in _ROUTE_ALLOWLIST:
            parts.append(segment)
        else:
            parts.append("<segment>")
    return "/".join(parts)


def scrub_survey_report(raw) -> dict:
    """Rebuild a survey report under a strict allowlist schema.

    Unknown keys are dropped at every level; verbatim strings survive
    only as allowlisted structural vocabulary. Returns a fresh dict
    containing only known-safe fields.
    """
    if not isinstance(raw, dict):
        raise SurveyError("survey_not_object")
    out: dict = {}
    if type(raw.get("surveyVersion")) is int:
        out["surveyVersion"] = raw["surveyVersion"]
    adapter_version = raw.get("adapterVersion")
    if isinstance(adapter_version, str) and re.fullmatch(r"[0-9]+", adapter_version):
        out["adapterVersion"] = adapter_version
    ts = _clean_int(raw.get("ts"), cap=99_999_999_999_999)
    if ts is not None:
        out["ts"] = ts
    origin = raw.get("origin")
    if isinstance(origin, str) and _ORIGIN_RE.fullmatch(origin):
        out["origin"] = origin
    page_instance = raw.get("pageInstanceId")
    if isinstance(page_instance, str) and _PAGE_INSTANCE_RE.fullmatch(page_instance):
        out["pageInstanceId"] = page_instance

    href_in = raw.get("href") if isinstance(raw.get("href"), dict) else {}
    href: dict = {}
    template = _clean_path_template(href_in.get("pathTemplate"))
    if template is not None:
        href["pathTemplate"] = template
    count = _clean_int(href_in.get("searchParamCount"), cap=1000)
    href["searchParamCount"] = count if count is not None else 0
    href["hashPresent"] = _clean_bool(href_in.get("hashPresent"))
    out["href"] = href

    conv_in = raw.get("conversation") if isinstance(raw.get("conversation"), dict) else {}
    sources = []
    for source in conv_in.get("sources") or []:
        if not isinstance(source, dict) or len(sources) >= 8:
            continue
        name = source.get("source")
        sources.append(
            {
                "source": name
                if isinstance(name, str) and name in _SOURCE_ALLOWLIST
                else "unknown",
                "patternMatched": _clean_bool(source.get("patternMatched")),
                "keyLength": _clean_int(source.get("keyLength"), cap=100_000) or 0,
                "keyFingerprint": _clean_fp(source.get("keyFingerprint")),
            }
        )
    out["conversation"] = {
        "primaryKeyPresent": _clean_bool(conv_in.get("primaryKeyPresent")),
        "primaryKeyLength": _clean_int(conv_in.get("primaryKeyLength"), cap=100_000) or 0,
        "primaryKeyFingerprint": _clean_fp(conv_in.get("primaryKeyFingerprint")),
        "sources": sources,
    }

    login_in = raw.get("login") if isinstance(raw.get("login"), dict) else {}
    out["login"] = {
        "passwordInputCount": _clean_int(login_in.get("passwordInputCount"), cap=1000) or 0
    }

    busy_in = raw.get("busy") if isinstance(raw.get("busy"), dict) else {}
    hits: dict = {}
    raw_hits = busy_in.get("streamingSelectorHits")
    if isinstance(raw_hits, dict):
        for key, val in list(raw_hits.items())[:16]:
            if isinstance(key, str) and _SELECTOR_RE.fullmatch(key):
                cleaned = _clean_int(val, cap=100_000)
                if cleaned is not None:
                    hits[key] = cleaned
    out["busy"] = {
        "pageStreaming": _clean_bool(busy_in.get("pageStreaming")),
        "ariaBusyCount": _clean_int(busy_in.get("ariaBusyCount"), cap=100_000) or 0,
        "streamingSelectorHits": hits,
    }

    scan_in = raw.get("scan") if isinstance(raw.get("scan"), dict) else {}
    out["scan"] = {
        "elementsScanned": _clean_int(scan_in.get("elementsScanned")) or 0,
        "scanTruncated": _clean_bool(scan_in.get("scanTruncated")),
        "rootTag": _clean_tag(scan_in.get("rootTag")),
    }

    msgs_in = raw.get("messages") if isinstance(raw.get("messages"), dict) else {}
    nodes = []
    for node in (msgs_in.get("nodes") or [])[:MAX_NODES]:
        if not isinstance(node, dict):
            continue
        attrs = []
        for entry in (node.get("attrs") or [])[:MAX_ATTRS_PER_NODE]:
            cleaned = _clean_attr_entry(entry)
            if cleaned is not None:
                attrs.append(cleaned)
        nodes.append(
            {
                "tag": _clean_tag(node.get("tag")),
                "textLength": _clean_int(node.get("textLength")) or 0,
                "attrs": attrs,
            }
        )
    out["messages"] = {
        "nodeCount": _clean_int(msgs_in.get("nodeCount")) or 0,
        "nodes": nodes,
    }

    composers = []
    for comp in (raw.get("composers") or [])[:MAX_CANDIDATES]:
        if not isinstance(comp, dict):
            continue
        kind = comp.get("kind")
        type_attr = comp.get("typeAttr")
        editable = comp.get("contentEditableAttr")
        name_attr = _clean_attr_entry(comp.get("nameAttr") or {})
        aria = _clean_attr_entry(comp.get("ariaLabel") or {})
        composers.append(
            {
                "tag": _clean_tag(comp.get("tag")),
                "kind": kind if isinstance(kind, str) and kind in _KIND_ALLOWLIST else "other",
                "typeAttr": type_attr
                if isinstance(type_attr, str) and type_attr in _TYPE_ALLOWLIST
                else None,
                "contentEditableAttr": (
                    editable
                    if isinstance(editable, str) and editable in ("true", "false", "")
                    else None
                ),
                "hasValueProperty": _clean_bool(comp.get("hasValueProperty")),
                "readOnly": _clean_bool(comp.get("readOnly")),
                "disabled": _clean_bool(comp.get("disabled")),
                "nameAttr": name_attr or {"name": "name"},
                "ariaLabel": aria or {"name": "aria-label"},
                "placeholderPresent": _clean_bool(comp.get("placeholderPresent")),
                "valueLength": _clean_int(comp.get("valueLength"), cap=1_000_000),
                "textLength": _clean_int(comp.get("textLength")) or 0,
            }
        )
    out["composers"] = composers

    buttons = []
    for btn in (raw.get("sendButtons") or [])[:MAX_CANDIDATES]:
        if not isinstance(btn, dict):
            continue
        type_attr = btn.get("typeAttr")
        aria = _clean_attr_entry(btn.get("ariaLabel") or {})
        buttons.append(
            {
                "tag": _clean_tag(btn.get("tag")),
                "typeAttr": type_attr
                if isinstance(type_attr, str) and type_attr in _TYPE_ALLOWLIST
                else None,
                "disabled": _clean_bool(btn.get("disabled")),
                "ariaLabel": aria or {"name": "aria-label"},
                "textLength": _clean_int(btn.get("textLength")) or 0,
                "textFingerprint": _clean_fp(btn.get("textFingerprint")),
            }
        )
    out["sendButtons"] = buttons
    return out


def load_survey_report(path: str | Path) -> dict:
    """Load + scrub a survey JSON file under a hard size cap."""
    data = Path(path).read_bytes()
    if len(data) > MAX_SURVEY_BYTES:
        raise SurveyError("survey_too_large")
    try:
        raw = json.loads(data.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise SurveyError("survey_not_json") from exc
    return scrub_survey_report(raw)


def _str_or_none(value) -> str | None:
    return value if isinstance(value, str) and value else None


def _int_or_zero(value) -> int:
    return value if type(value) is int and value >= 0 else 0


def _list_or_empty(value) -> list:
    return value if isinstance(value, list) else []


def _attr_candidate_analysis(nodes: list) -> dict:
    """Evidence-based candidate detection over sampled message nodes.

    Looks at which attributes are present on (nearly) every sampled
    node and what their value shapes are. Nothing here assumes the
    prototype's CONFIG names are right; the pilot records the MEASURED
    names and the owner confirms them visually.
    """
    sampled = [n for n in nodes if isinstance(n, dict)][:MAX_NODES]
    total = len(sampled)
    if total == 0:
        return {"sampled": 0, "stable_id_candidates": [], "role_candidates": [],
                "completion_candidates": []}
    present: dict[str, int] = {}
    distinct: dict[str, set[str]] = {}
    enum_values: dict[str, set[str]] = {}
    for node in sampled:
        attrs = node.get("attrs")
        if not isinstance(attrs, list):
            continue
        for entry in attrs[:MAX_ATTRS_PER_NODE]:
            if not isinstance(entry, dict):
                continue
            name = _str_or_none(entry.get("name"))
            if name is None:
                continue
            present[name] = present.get(name, 0) + 1
            fp = _str_or_none(entry.get("fingerprint"))
            if fp:
                distinct.setdefault(name, set()).add(fp)
            val = _str_or_none(entry.get("enumValue"))
            if val is not None:
                enum_values.setdefault(name, set()).add(val)
    threshold = total if total < 3 else total - 1  # near-ubiquitous
    stable, role, completion = [], [], []
    for name, count in sorted(present.items()):
        if count < threshold:
            continue
        values = sorted(enum_values.get(name, set()))
        distinct_count = len(distinct.get(name, set()))
        lowered = name.lower()
        if distinct_count >= max(2, total // 2) and "id" in lowered:
            stable.append(name)
        if values and len(values) <= 4 and all(
            len(v) <= 32 for v in values
        ):
            lowered_values = {v.lower() for v in values}
            if lowered_values <= {"true", "false"}:
                completion.append({"attr": name, "values": values})
            elif lowered_values & {"assistant", "owner", "user", "ai", "human"}:
                role.append({"attr": name, "values": values})
    return {
        "sampled": total,
        "stable_id_candidates": stable,
        "role_candidates": role,
        "completion_candidates": completion,
    }


def assess_survey_report(raw, *, owner_confirmations=frozenset()) -> dict:
    """Assess a (scrubbed) survey report. Content-free verdict only.

    ``owner_confirmations`` names facts the owner visually confirmed
    against the page; only those facts may leave ``candidate``.
    """
    report = scrub_survey_report(raw)
    confirmed = set(owner_confirmations) & _CONFIRMABLE
    if report.get("surveyVersion") != SURVEY_VERSION:
        raise SurveyError("survey_version_unsupported")
    origin = _str_or_none(report.get("origin"))

    def status(fact: str, candidate_status: str) -> str:
        if candidate_status == "candidate" and fact in confirmed:
            return "owner_confirmed"
        return candidate_status

    # --- conversation identity -----------------------------------------
    conversation = report.get("conversation")
    if not isinstance(conversation, dict):
        conversation = {}
    sources = [s for s in _list_or_empty(conversation.get("sources")) if isinstance(s, dict)]
    agreeing = sum(1 for s in sources if s.get("patternMatched") is True)
    fingerprints = {
        s.get("keyFingerprint")
        for s in sources
        if isinstance(s.get("keyFingerprint"), str) and s.get("keyFingerprint")
    }
    primary_fp = _str_or_none(conversation.get("primaryKeyFingerprint"))
    if primary_fp is None:
        conv_status = "missing"
    elif len(fingerprints) > 1:
        conv_status = "ambiguous"
    elif agreeing >= 1:
        conv_status = "candidate"
    else:
        conv_status = "ambiguous"
    href = report.get("href") if isinstance(report.get("href"), dict) else {}

    # --- messages --------------------------------------------------------
    messages = report.get("messages") if isinstance(report.get("messages"), dict) else {}
    nodes = _list_or_empty(messages.get("nodes"))
    node_count = _int_or_zero(messages.get("nodeCount"))
    analysis = _attr_candidate_analysis(nodes)
    if node_count == 0:
        msg_status = "missing"
    elif analysis["stable_id_candidates"] or analysis["role_candidates"]:
        msg_status = "candidate"
    else:
        msg_status = "candidate_no_markers"
    has_completion_marker = bool(analysis["completion_candidates"])
    busy = report.get("busy") if isinstance(report.get("busy"), dict) else {}
    busy_count = _int_or_zero(busy.get("ariaBusyCount"))
    page_streaming = busy.get("pageStreaming") is True
    if has_completion_marker:
        completion_status = "candidate"
    elif busy_count or page_streaming:
        completion_status = "candidate"
    else:
        completion_status = "missing"

    # --- composer / send ---------------------------------------------------
    composers = [c for c in _list_or_empty(report.get("composers")) if isinstance(c, dict)]
    composers = composers[:MAX_CANDIDATES]
    kinds = sorted({str(c.get("kind")) for c in composers if c.get("kind")})
    if not composers:
        composer_status = "missing"
    elif len(composers) == 1:
        composer_status = "candidate"
    else:
        composer_status = "ambiguous"
    single_candidate_kind = kinds[0] if len(composers) == 1 and kinds else None
    if single_candidate_kind == "contenteditable":
        draft_write = "unsupported_contenteditable"
    elif single_candidate_kind in ("textarea", "input"):
        draft_write = "untested_readonly"
    elif composers:
        draft_write = "ambiguous"
    else:
        draft_write = "missing"
    send_buttons = [
        b for b in _list_or_empty(report.get("sendButtons")) if isinstance(b, dict)
    ][:MAX_CANDIDATES]
    if not send_buttons:
        send_status = "missing"
    elif len(send_buttons) == 1:
        send_status = "candidate"
    else:
        send_status = "ambiguous"
    login = report.get("login") if isinstance(report.get("login"), dict) else {}
    password_count = _int_or_zero(login.get("passwordInputCount"))

    conv_final = status("conversation_identity", conv_status)
    msg_final = status("messages", msg_status)
    composer_final = status("composer", composer_status)
    send_final = status("send_button", send_status)
    completion_final = status("completion", completion_status)
    mapping_ready = (
        conv_final == "owner_confirmed"
        and msg_final == "owner_confirmed"
        and composer_final == "owner_confirmed"
        and send_final == "owner_confirmed"
        and completion_final in ("owner_confirmed", "candidate")
    )
    warnings = []
    if conv_status == "ambiguous":
        warnings.append("conversation_sources_disagree")
    if msg_status == "candidate_no_markers":
        warnings.append("message_markers_not_found_reads_will_fail_closed")
    if composer_status == "ambiguous":
        warnings.append("multiple_composer_candidates_owner_must_pick_one")
    if draft_write == "unsupported_contenteditable":
        warnings.append("contenteditable_composer_adapter_refuses_until_drill")
    if password_count:
        warnings.append("password_input_present_possible_login_wall")
    if report.get("scan", {}).get("scanTruncated") is True:
        warnings.append("element_scan_truncated_raise_cap_before_trusting_counts")

    return {
        "survey_version": SURVEY_VERSION,
        "origin": {
            "status": "candidate" if origin else "missing",
            "is_https": bool(origin and origin.startswith("https://")),
            "origin_present": origin is not None,
        },
        "conversation_identity": {
            "status": conv_final,
            "primary_key_fingerprint": primary_fp,
            "primary_key_length": _int_or_zero(conversation.get("primaryKeyLength")),
            "path_template": _str_or_none(href.get("pathTemplate")),
            "sources_pattern_matched": agreeing,
            "sources_distinct_fingerprints": len(fingerprints),
        },
        "page_instance": {
            "status": "established_own_marker"
            if _str_or_none(report.get("pageInstanceId"))
            else "missing"
        },
        "messages": {
            "status": msg_final,
            "node_count": node_count,
            "stable_id_attr_candidates": analysis["stable_id_candidates"],
            "role_attr_candidates": analysis["role_candidates"],
            "completion_attr_candidates": analysis["completion_candidates"],
        },
        "completion": {
            "status": completion_final,
            "busy_marker_count": busy_count,
            "page_streaming_at_survey": page_streaming,
        },
        "composer": {
            "status": composer_final,
            "candidate_count": len(composers),
            "kinds": kinds,
            "draft_state": (
                "nonempty"
                if any(
                    type(c.get("valueLength")) is int and c.get("valueLength", 0) > 0
                    for c in composers
                )
                else ("empty_or_unknown")
            ),
            "single_draft_write": draft_write,
        },
        "send_button": {
            "status": send_final,
            "candidate_count": len(send_buttons),
            "any_enabled": any(b.get("disabled") is False for b in send_buttons),
        },
        "login_wall": {
            # Absence of our guessed selector proves nothing about the
            # real site; only the owner can attest the visual state.
            "status": "unverified",
            "password_input_count": password_count,
        },
        "phase_gates": {
            "readonly_mapping": "ready" if mapping_ready else "blocked",
            "background_readonly": "blocked_pending_mapping",
            "supervised_send": "blocked_pending_supervised_draft_drill",
            "portions": "blocked_pending_continuation_evidence",
        },
        "warnings": warnings,
    }


def _conversation_fingerprint(report: dict) -> str | None:
    conversation = report.get("conversation")
    if isinstance(conversation, dict):
        return _str_or_none(conversation.get("primaryKeyFingerprint"))
    return None


def _stable_id_fingerprints(report: dict) -> set[str]:
    messages = report.get("messages") if isinstance(report.get("messages"), dict) else {}
    out = set()
    for node in _list_or_empty(messages.get("nodes")):
        if not isinstance(node, dict):
            continue
        for entry in _list_or_empty(node.get("attrs")):
            if isinstance(entry, dict):
                fp = _str_or_none(entry.get("fingerprint"))
                name = (entry.get("name") or "").lower()
                if fp and "id" in name:
                    out.add(fp)
    return out


def compare_survey_reports(before_raw, after_raw) -> dict:
    """Content-free before/after diff (e.g. across a reload)."""
    before = scrub_survey_report(before_raw)
    after = scrub_survey_report(after_raw)
    b_msgs = before.get("messages") if isinstance(before.get("messages"), dict) else {}
    a_msgs = after.get("messages") if isinstance(after.get("messages"), dict) else {}
    b_fp = _conversation_fingerprint(before)
    a_fp = _conversation_fingerprint(after)
    b_ids, a_ids = _stable_id_fingerprints(before), _stable_id_fingerprints(after)
    return {
        "same_origin": before.get("origin") == after.get("origin"),
        "same_conversation_fingerprint": (
            None if b_fp is None or a_fp is None else b_fp == a_fp
        ),
        "page_instance_changed": (
            before.get("pageInstanceId") != after.get("pageInstanceId")
        ),
        "message_node_count_before": _int_or_zero(b_msgs.get("nodeCount")),
        "message_node_count_after": _int_or_zero(a_msgs.get("nodeCount")),
        "stable_id_fingerprints_overlap": len(b_ids & a_ids),
        "stable_id_fingerprints_before": len(b_ids),
        "stable_id_fingerprints_after": len(a_ids),
        "composer_candidate_count_before": len(_list_or_empty(before.get("composers"))),
        "composer_candidate_count_after": len(_list_or_empty(after.get("composers"))),
    }


def _parse_confirmations(value: str | None) -> frozenset:
    if not value:
        return frozenset()
    names = {part.strip() for part in value.split(",") if part.strip()}
    unknown = names - _CONFIRMABLE
    if unknown:
        raise SurveyError("confirmation_unknown_fact")
    return frozenset(names)


def main(argv: list[str] | None = None) -> int:
    args = list(argv if argv is not None else sys.argv[1:])
    try:
        if args[:1] == ["assess"] and len(args) >= 2:
            confirmations = frozenset()
            rest = args[2:]
            if rest[:1] == ["--confirm"] and len(rest) == 2:
                confirmations = _parse_confirmations(rest[1])
            elif rest:
                raise SurveyError("usage")
            report = load_survey_report(args[1])
            print(json.dumps(assess_survey_report(report, owner_confirmations=confirmations),
                             indent=2, sort_keys=True))
            return 0
        if args[:1] == ["compare"] and len(args) == 3:
            before = load_survey_report(args[1])
            after = load_survey_report(args[2])
            print(json.dumps(compare_survey_reports(before, after),
                             indent=2, sort_keys=True))
            return 0
        print(json.dumps({"error": "usage"}), file=sys.stderr)
        return 2
    except SurveyError as exc:
        print(json.dumps({"error": exc.reason}), file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
