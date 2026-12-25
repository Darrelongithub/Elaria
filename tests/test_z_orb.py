"""The orb: there while she is with you, gone when she isn't, never stuck."""
import asyncio

import pytest

from assistant import daemon as daemon_module
from assistant.daemon import _NEVER_MIND, Daemon


class Surface:
    def __init__(self, failures=0):
        self.shown, self.failures, self.last_state = [], failures, None

    def state(self, state):
        if self.failures:
            self.failures -= 1
            raise TimeoutError
        self.shown.append(state)
        self.last_state = state


@pytest.fixture
def her(config):
    d = Daemon(config)
    yield d
    d.store.close()


async def test_it_stays_while_she_thinks_and_goes_after(her):
    her._nus_surface = Surface()
    her._nus_surface_state = None
    for state, reason in (("armed", None), ("open", "called by name"), ("armed", "request heard"),
                          ("muted", "reply pending"), ("armed", "unmuted")):
        await her._emit_capture_state(state, reason=reason)
    assert her._nus_surface.shown == ["armed", "open", "thinking", "muted", "armed"]


async def test_a_missed_message_is_sent_again(her, monkeypatch):
    real = asyncio.sleep
    monkeypatch.setattr(daemon_module.asyncio, "sleep", lambda s: real(0))
    her._nus_surface, her._nus_surface_state = Surface(failures=2), "open"
    await her._emit_capture_state("armed", reason="quiet")
    for _ in range(100):
        await real(0.005)
        if her._nus_surface.shown:
            break
    assert her._nus_surface.shown == ["armed"]
    assert not her._background_tasks


@pytest.mark.parametrize("reply, left, talk", [
    ({"reply": "On it.", "via": "local-desk"}, None, None),
    ({"reply": "Which one?", "via": "local-desk"}, 10.0, "called"),
    ({"reply": "Lions sleep a lot.", "via": "gemini"}, 5.0, "called")])
async def test_how_long_she_waits_for_more(her, reply, left, talk):
    async def yes(voice):
        return True

    async def words(*a, **k):
        return "do the thing", None

    async def ask(params):
        return reply

    her._voice_passes, her._wake_words, her._ask = yes, words, ask
    her._wake_capture_busy = lambda: None
    await her._call_answer(b"\0" * 32000, b"\0" * 32000, None)
    assert her._talk == talk and (left is None or her._talk_left == left)


@pytest.mark.parametrize("text", ["Never mind.", "okay, never mind", "Forget it", "nothing, thanks"])
def test_never_mind_ends_it(text):
    assert _NEVER_MIND.match(text)


@pytest.mark.parametrize("text", ["never mind the volume, open chrome", "nothing is playing", "forget that reminder"])
def test_but_not_a_request(text):
    assert not _NEVER_MIND.match(text)


async def test_she_finds_a_desktop_that_starts_after_her(monkeypatch, tmp_path):
    import socket

    from assistant import desk

    for name in ("WAYLAND_DISPLAY", "HYPRLAND_INSTANCE_SIGNATURE"):
        monkeypatch.setenv(name, "")
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(tmp_path))
    joining = asyncio.create_task(desk.join_session(every=0.01))
    await asyncio.sleep(0.03)
    assert not joining.done()
    (tmp_path / "hypr" / "abc").mkdir(parents=True)
    with socket.socket(socket.AF_UNIX) as screen, socket.socket(socket.AF_UNIX) as hypr:
        screen.bind(str(tmp_path / "wayland-1"))
        hypr.bind(str(tmp_path / "hypr" / "abc" / ".socket.sock"))
        assert await asyncio.wait_for(joining, 2) is True
    assert desk.os.environ["WAYLAND_DISPLAY"] == "wayland-1"
    assert desk.os.environ["HYPRLAND_INSTANCE_SIGNATURE"] == "abc"
