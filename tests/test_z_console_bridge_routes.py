"""The console passes requests to the daemon and shows what comes back."""
import importlib.util
from pathlib import Path

import pytest

SPEC = importlib.util.spec_from_file_location(
    "console_bridge_routes", Path(__file__).parents[1] / "console" / "bridge.py")
bridge = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(bridge)


@pytest.mark.parametrize("text", [
    "open my essay", "whatsapp mum: hi", "read notes.txt", "can you open firefox?",
    "send an email to Sam", "what can you do?", "Elaria, close spotify"])
def test_requests_reach_the_daemon(text):
    assert bridge.capability_boundary(text) is None


def test_the_route_list_is_still_there_when_asked_for():
    assert "Registered routes" in bridge.capability_boundary("capabilities")


@pytest.mark.parametrize("via,model,provenance", [
    ("local-desk", None, "local-daemon"), ("local-no-path", None, "local-daemon"),
    ("errand", None, "local-daemon"), ("gemini-file", "m", "live-model"),
    ("gemini-screen", "m", "live-model"), ("gemini", "m", "live-model")])
def test_known_answers_are_shown_as_written(via, model, provenance):
    made = bridge.reply_message({"mode": "live", "via": via, "model": model, "reply": "Done."}, 1)
    assert made["text"] == "Done." and made["provenance"] == provenance


@pytest.mark.parametrize("via,model", [
    ("gemini", None), ("mystery", "m"), ("local", None), ("local-queue", None),
    ("local-timeout-fallback", None), ("withheld", "m")])
def test_unknown_or_undelivered_answers_still_are_not(via, model):
    made = bridge.reply_message({"mode": "live", "via": via, "model": model, "reply": "Done."}, 1)
    assert "text" not in made and made["error"]
