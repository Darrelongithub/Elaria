"""Screen privacy — pointing refuses an incomplete accessibility tree (issue #240).

The one-shot AT-SPI read now fails closed on every cap, null/failed node and
unreadable subtree; the frame carries an explicit ``incomplete`` reason and
every grounding consumer refuses: AT-SPI element targets, VLM pixel targets,
``semantic_target``, ``draw`` and the pointer orchestration itself.

No real AT-SPI, compositor or hardware is involved: capture, surface and
journal are injected fakes; pixels never leave the process.
"""

from __future__ import annotations

import asyncio
import json
import struct
import time

from assistant import observation
from assistant.nus_pointer import (
    INCOMPLETE_REFUSAL,
    Pointer,
    _validate_vlm_output,
    draw,
)
from assistant.safety_journal import OUTCOME_REFUSED

PNG = (b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR"
       + struct.pack(">II", 1280, 720))


class Surface:
    """Records ring IPC calls instead of talking to quickshell."""

    def __init__(self):
        self.calls: list[tuple] = []

    def send(self, *args):
        self.calls.append(args)


class Journal:
    """Minimal SafetyJournal stand-in recording begin/observe pairs."""

    def __init__(self):
        self.begun: list[tuple[str, dict]] = []
        self.observed: list[tuple[str, str, dict]] = []

    def begin(self, actor, action, **kwargs):
        self.begun.append((action, kwargs))
        return "act-1"

    def observe(self, action_id, outcome, **kwargs):
        self.observed.append((action_id, outcome, kwargs))


def make_frame(*, incomplete="", elements=(), title="Sign in"):
    output = observation.Output("eDP-1", (-1280, 0, 1280, 720), 1)
    return observation.Frame(
        frame_id="frame-1",
        snapshot_id="snap-1",
        png_sha256="a" * 64,
        width=1280,
        height=720,
        output=output,
        captured_at=time.monotonic(),
        elements=elements,
        focus=title,
        incomplete=incomplete,
    )


def make_pointer(frame, *, png=PNG, journal=None, vlm=None, surface=None):
    surface = surface if surface is not None else Surface()

    def capture():
        return frame, png

    pointer = Pointer(
        surface,
        capture=capture,
        desktop=lambda: ("focus", frame.output, 1),
        safety_journal=journal if journal is not None else Journal(),
        vlm_grounder=vlm,
    )
    return pointer, surface


def test_point_refuses_when_the_accessibility_tree_is_incomplete():
    journal = Journal()
    frame = make_frame(incomplete="node-cap")

    def vlm_must_not_run(request):
        raise AssertionError("VLM must not run on an incomplete frame")

    pointer, surface = make_pointer(frame, journal=journal, vlm=vlm_must_not_run)
    outcome = asyncio.run(pointer.point_instruction("point at the Log In button"))

    assert outcome.pointed is False
    assert outcome.refusal == "incomplete_tree"
    assert outcome.reply == INCOMPLETE_REFUSAL
    assert outcome.resolution is None
    assert outcome.vlm_attempted is False
    assert outcome.vlm_calls == 0

    sent = [call[0] for call in surface.calls]
    assert "pointAt" not in sent            # no ring, no marker
    assert "clearPoint" in sent             # pre-capture clear still ran
    assert sent.count("suspendPill") == 2   # capture ran, then the pill lifted

    action, _detail = journal.begun[0]
    assert action == "nus_pointer.point"
    action_id, outcome_name, observed = journal.observed[0]
    assert action_id == "act-1"
    assert outcome_name == OUTCOME_REFUSED
    detail = observed["detail"]
    assert detail["reason"] == "incomplete_tree"
    assert detail["incomplete"] == "node-cap"


def test_point_refuses_on_a_helper_crash_frame():
    # capture() marks a failed helper read as incomplete='read-error'.
    pointer, surface = make_pointer(make_frame(incomplete="read-error"))
    outcome = asyncio.run(pointer.point_instruction("point at Settings"))
    assert outcome.pointed is False
    assert outcome.refusal == "incomplete_tree"
    assert [call[0] for call in surface.calls].count("pointAt") == 0


def test_ground_refuses_element_and_pixel_targets_on_an_incomplete_frame():
    element = observation.Element(
        "0", "Log In", "push button", (-100, 100, 90, 32))
    frame = make_frame(incomplete="visit-cap", elements=(element,))

    element_target = {"kind": "element", "id": "0", "confidence": 1,
                      "frame_id": frame.frame_id, "snapshot_id": frame.snapshot_id}
    pixel_target = {"kind": "bbox", "x": .1, "y": .1, "w": .1, "h": .1,
                    "confidence": .9, "label": "button",
                    "frame_id": frame.frame_id, "snapshot_id": frame.snapshot_id}

    assert observation.semantic_target(frame, "Log In") is None
    assert observation.ground(frame, element_target) is None
    assert observation.ground(frame, pixel_target) is None

    surface = Surface()
    assert draw(surface, frame, pixel_target) is None
    assert surface.calls == []


def test_vlm_validation_refuses_on_an_incomplete_frame():
    frame = make_frame(incomplete="read-error")
    raw = json.dumps({
        "target": {"x": .1, "y": .1, "w": .1, "h": .1, "label": "Log In"},
        "confidence": .9,
        "sensitive": False,
    })
    assert _validate_vlm_output(raw, frame, "point at Log In") == (
        None, None, "incomplete")


def test_complete_frame_still_points():
    """Control: the refusal is about incompleteness, not pointing itself."""
    element = observation.Element(
        "0", "Log In", "push button", (-100, 100, 90, 32))
    frame = make_frame(elements=(element,))
    pointer, surface = make_pointer(frame)

    outcome = asyncio.run(pointer.point_instruction("point at Log In"))

    assert outcome.pointed is True
    assert outcome.refusal is None
    assert outcome.grounding_source == "atspi"
    assert any(call[0] == "pointAt" for call in surface.calls)


def test_sensitive_query_refusal_is_unchanged_and_precedes_capture():
    """The pre-capture sensitive refusal still wins before any frame exists."""
    captured = []

    def capture():
        captured.append(True)
        raise AssertionError("capture must not run for a sensitive query")

    pointer = Pointer(Surface(), capture=capture,
                      desktop=lambda: ("focus", make_frame().output, 1),
                      safety_journal=Journal())
    outcome = asyncio.run(pointer.point_instruction("point at my card number"))
    assert outcome.pointed is False
    assert outcome.refusal == "sensitive"
    assert captured == []



def test_point_refuses_when_the_window_could_not_be_selected():
    """Combined review of #255: an unresolved focused window (no candidate or
    multiple candidates) yields no element map, so even the pixel lane must
    refuse rather than ground blind."""
    journal = Journal()

    def vlm_must_not_run(request):
        raise AssertionError("VLM must not run without an element map")

    pointer, surface = make_pointer(
        make_frame(incomplete="window-unresolved"), journal=journal,
        vlm=vlm_must_not_run)
    outcome = asyncio.run(pointer.point_instruction("point at the Log In button"))

    assert outcome.pointed is False
    assert outcome.refusal == "incomplete_tree"
    assert outcome.reply == INCOMPLETE_REFUSAL
    assert outcome.vlm_attempted is False
    assert outcome.vlm_calls == 0
    assert [call[0] for call in surface.calls].count("pointAt") == 0
    _action_id, outcome_name, observed = journal.observed[0]
    assert outcome_name == OUTCOME_REFUSED
    assert observed["detail"]["reason"] == "incomplete_tree"
    assert observed["detail"]["incomplete"] == "window-unresolved"
