"""When the internet goes mid-question she says so soon, and never gives up on a slow answer."""
import asyncio
import time
from types import SimpleNamespace

import pytest

from assistant.daemon import CutOff, Daemon


@pytest.fixture
def quick(config, monkeypatch):
    daemon = Daemon(config)
    monkeypatch.setattr(Daemon, "SLOW_S", 0.05)
    monkeypatch.setattr(Daemon, "LOOK_S", 0.05)
    yield daemon
    daemon.store.close()


def _internet(daemon, monkeypatch, *answers):
    left = list(answers)
    monkeypatch.setattr(daemon.mode_manager, "refresh",
                        lambda force=False: SimpleNamespace(is_offline=not (left.pop(0) if len(left) > 1 else left[0])))


async def _slow(seconds, ended):
    try:
        await asyncio.sleep(seconds)
        return "answer"
    finally:
        ended.append(True)


async def test_a_slow_answer_is_waited_for_while_connected(quick, monkeypatch):
    _internet(quick, monkeypatch, True)
    assert await quick._while_connected(_slow(0.6, [])) == "answer"


async def test_one_bad_look_is_not_the_end(quick, monkeypatch):
    _internet(quick, monkeypatch, False, True)
    assert await quick._while_connected(_slow(1.0, [])) == "answer"


async def test_gone_twice_ends_the_wait_and_the_question(quick, monkeypatch):
    _internet(quick, monkeypatch, False)
    began, ended = time.monotonic(), []
    with pytest.raises(CutOff):
        await quick._while_connected(_slow(20, ended))
    await asyncio.sleep(0)
    assert time.monotonic() - began < 3 and ended


async def test_a_look_that_never_returns_counts_as_gone(quick, monkeypatch):
    monkeypatch.setattr(quick.mode_manager, "refresh", lambda force=False: time.sleep(1.5))
    began = time.monotonic()
    with pytest.raises(CutOff):
        await quick._while_connected(_slow(20, []))
    assert time.monotonic() - began < 1.4


async def test_an_error_is_passed_on(quick):
    async def broken():
        raise ValueError("x")
    with pytest.raises(ValueError, match="x"):
        await quick._while_connected(broken())
