"""Phase gates for the owner-supervised browser-link pilot.

Pure, content-free gate logic walked by the owner (hand on keyboard,
test profile) in the order documented in
``browser/elaria-arena-link/README.md``. No gate opens on a guess:

* a read-only survey alone never authorizes a send;
* continuation (multi-message) sends need BOTH the draft drill and
  observed receiver-waiting semantics — otherwise single-draft only;
* a stopped session or an uncertain pending attempt blocks every
  later step until a human reconciles by reading the page.

``next_authorized_step`` returns the single next step the evidence
supports; ``authorize_long_send`` maps that evidence onto the exact
``ScopedTabTransport.send`` kwargs for long messages.
"""

from __future__ import annotations

from dataclasses import dataclass

from .contract import MAX_TOTAL_CHARS, check_single_draft_capacity


@dataclass(frozen=True)
class PilotEvidence:
    """Owner-attested pilot facts (booleans set by observing the laptop)."""

    mapping_ready: bool = False  # survey assessed + owner visually confirmed
    background_readonly_passed: bool = False  # probe/read on background tab, no focus theft
    draft_preservation_passed: bool = False  # owner draft survived survey + refused send
    supervised_send_passed: bool = False  # one supervised send, readback exactly once
    stop_drill_passed: bool = False
    navigation_drill_passed: bool = False
    uncertain_send_drill_passed: bool = False
    single_draft_capacity_chars: int | None = None  # measured in the draft drill
    continuation_verified: bool = False  # receiver observed waiting for portions
    session_stopped: bool = False
    uncertain_pending: bool = False

    def __post_init__(self) -> None:
        # Every flag must be a LITERAL bool. Strings like "false" are
        # truthy in Python and must never masquerade as evidence:
        # hostile/coerced types fail closed at construction.
        for name in (
            "mapping_ready",
            "background_readonly_passed",
            "draft_preservation_passed",
            "supervised_send_passed",
            "stop_drill_passed",
            "navigation_drill_passed",
            "uncertain_send_drill_passed",
            "continuation_verified",
            "session_stopped",
            "uncertain_pending",
        ):
            if type(getattr(self, name)) is not bool:
                raise TypeError(f"PilotEvidence.{name} must be a literal bool")
        if self.single_draft_capacity_chars is not None:
            check_single_draft_capacity(self.single_draft_capacity_chars)


def next_authorized_step(evidence: PilotEvidence) -> dict:
    """The one step the evidence authorizes. Content-free verdict."""
    if evidence.session_stopped or evidence.uncertain_pending:
        return {
            "step": "stop_and_reconcile_manually",
            "reason": "uncertain_pending" if evidence.uncertain_pending else "session_stopped",
            "send_authorized": False,
        }
    if not evidence.mapping_ready:
        return {"step": "read_only_survey", "reason": "mapping_not_ready",
                "send_authorized": False}
    if not evidence.background_readonly_passed:
        return {"step": "background_readonly_checks", "reason": "background_unverified",
                "send_authorized": False}
    if not evidence.draft_preservation_passed:
        return {"step": "draft_preservation_drill", "reason": "draft_guard_unverified",
                "send_authorized": False}
    if not evidence.supervised_send_passed:
        return {"step": "supervised_single_send", "reason": "send_path_unverified",
                "send_authorized": True}
    if not (
        evidence.stop_drill_passed
        and evidence.navigation_drill_passed
        and evidence.uncertain_send_drill_passed
    ):
        return {"step": "failure_drills", "reason": "drills_incomplete",
                "send_authorized": True}
    return {"step": "pilot_complete_for_single_draft", "reason": "ok",
            "send_authorized": True}


def authorize_long_send(evidence: PilotEvidence, text_len: int) -> dict:
    """Send kwargs for a long message, or a blocked verdict.

    Preference order: (1) one verified single draft, (2) ordered
    portions only with verified continuation semantics. NEVER
    truncate; uncertainty (missing evidence) always blocks.
    """
    if type(text_len) is not int or not 1 <= text_len <= MAX_TOTAL_CHARS:
        return {"authorized": False, "reason": "text_len_invalid"}
    step = next_authorized_step(evidence)
    # Long sends are authorized ONLY at the completed phase: the
    # supervised single send and every failure drill must already be
    # evidenced. (The supervised-send phase itself authorizes a SHORT
    # test send through the transport directly — never a long one.)
    if step["step"] != "pilot_complete_for_single_draft":
        return {"authorized": False, "reason": step["reason"], "step": step["step"]}
    capacity = evidence.single_draft_capacity_chars
    if capacity is not None and text_len <= capacity:
        return {
            "authorized": True,
            "strategy": "single_draft",
            "send_kwargs": {"single_draft_capacity_chars": capacity},
        }
    if evidence.continuation_verified:
        return {
            "authorized": True,
            "strategy": "portions_verified_continuation",
            "send_kwargs": {
                "portion_consent": True,
                "continuation_verified": True,
                "require_verified_continuation": True,
            },
        }
    if capacity is None:
        return {"authorized": False, "reason": "single_draft_capacity_unverified"}
    return {"authorized": False, "reason": "text_exceeds_verified_single_draft_capacity"}


def validate_pilot_attestation(raw: object, *, backend: str, targets: object) -> None:
    """Require a scoped, explicit owner attestation before autonomous arming.

    This checks the shape and scope of an owner's claim; it cannot independently
    verify that the drills were performed, the site remains unchanged, or the
    browser profile is trustworthy. It never grants window identity or send
    authority by itself.
    """
    flags = {
        "mapping_ready", "background_readonly_passed", "draft_preservation_passed",
        "supervised_send_passed", "stop_drill_passed", "navigation_drill_passed",
        "uncertain_send_drill_passed", "session_stopped", "uncertain_pending",
    }
    optional = {"single_draft_capacity_chars", "continuation_verified"}
    if (type(raw) is not dict or raw.get("owner_attested") is not True
            or raw.get("backend") != backend or backend not in {"browser_mcp", "extension"}
            or not flags.issubset(raw)
            or set(raw) - flags - optional - {"owner_attested", "backend", "targets"}):
        raise ValueError("complete scoped owner pilot attestation is required")
    if type(targets) not in (list, tuple) or not targets or type(raw.get("targets")) is not list:
        raise ValueError("pilot targets are required")

    def target_key(target):
        if type(target) is not dict or set(target) - {
                "tab_id", "origin", "conversation_key", "window_id", "profile_id"}:
            raise ValueError("invalid pilot target")
        tab_id, origin, key = target.get("tab_id"), target.get("origin"), target.get("conversation_key")
        window, profile = target.get("window_id"), target.get("profile_id")
        if (type(tab_id) is not int or tab_id < 0 or type(origin) is not str or not origin
                or type(key) is not str or not key
                or (window is not None and type(window) not in (int, str))
                or (profile is not None and type(profile) not in (int, str))):
            raise ValueError("invalid pilot target")
        return (tab_id, origin, key, window, profile)

    expected = [target_key(target) for target in targets]
    attested = [target_key(target) for target in raw["targets"]]
    if len(expected) != len(set(expected)) or len(attested) != len(set(attested)) or set(expected) != set(attested):
        raise ValueError("pilot attestation does not match designated tabs")
    values = {key: raw[key] for key in flags | optional if key in raw}
    try:
        evidence = PilotEvidence(**values)
    except (TypeError, ValueError) as exc:
        raise ValueError("invalid pilot evidence") from exc
    if next_authorized_step(evidence)["step"] != "pilot_complete_for_single_draft":
        raise ValueError("pilot drills are incomplete or recovery is pending")
