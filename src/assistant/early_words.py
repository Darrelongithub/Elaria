"""Words while they are still talking, on a line that is already open.

Sending a finished recording costs two seconds after the last word; sending it
as it is spoken costs half of one, inside the pause that ends the request
anyway (measured 2026-12-24). Only `Daemon` starts this, and only after the
voice lock has passed: nothing here decides who may be heard.
"""
from __future__ import annotations

import asyncio
import contextlib


#: Nobody ends a request on one of these.
_MORE = frozenset("""a about after also and are as at because before but by can could
for from has have if in into is like my no not of on or our plus so than that the their then
to um uh er erm hmm well was were when which while who will with would your""".split())


def sounds_finished(text: str) -> bool:
    """Would a listener start answering now? In doubt, no: they get more time."""
    words = text.lower().split()
    return (len(words) >= 2 and text.rstrip()[-1:] in ".?!" and not text.rstrip().endswith("..")
            and words[-1].strip(".,?!\"'") not in _MORE)


class EarlyWords:
    #: How long to wait for the last piece once they have finished.
    LAST_S = 2.5
    #: A cough or a door owes no words, and nothing ever says so. This long
    #: after the last pause, with no word half heard, there are none to come.
    SETTLE_S = 1.0

    def __init__(self, line):
        self._line, self._todo = line, asyncio.Queue()
        self._said: list[str] = []
        self._ended = self._after_end = 0
        self._half_heard, self._ended_at = False, 0.0
        self._news = asyncio.Event()
        self._task = asyncio.create_task(self._run())

    def add(self, pieces: list[bytes | None]) -> None:
        """Audio in order; None is a pause, which turns what came before into words."""
        for piece in pieces:
            self._todo.put_nowait(piece)

    async def _run(self) -> None:
        live = await asyncio.shield(self._line)
        if live is None:
            raise ConnectionError("no line")
        listen = asyncio.create_task(self._collect(live))
        try:
            talking = False
            while True:
                piece = await self._todo.get()
                if piece is None:
                    if talking:
                        self._after_end = 0
                        self._ended += 1
                        await live.activity_end()
                        self._ended_at = asyncio.get_running_loop().time()
                        talking = False
                    continue
                if not talking:
                    await live.activity_start()
                    talking = True
                for at in range(0, len(piece), 3200):
                    await live.send_audio(piece[at:at + 3200])
        finally:
            listen.cancel()
            await asyncio.gather(listen, return_exceptions=True)

    async def _collect(self, live) -> None:
        async for event in live.events():
            text = str(event.text or "").strip()
            if event.type == "final" and text:
                self._said.append(text)
                self._half_heard = False
                self._after_end += 1
                self._news.set()
            elif event.type == "interim" and text:
                self._half_heard = True

    def finished(self) -> bool:
        """Every word up to the last pause is here, and they sound complete."""
        return self._all_in() and sounds_finished(" ".join(self._said))

    @property
    def so_far(self) -> str:
        return " ".join(self._said)

    def _all_in(self) -> bool:
        # Every pause owes words, and the last pause owes the last ones.
        return bool(self._todo.empty() and self._ended
                    and len(self._said) >= self._ended and self._after_end)

    def _settled(self) -> bool:
        """The last sound was no speech: what came before it is the request."""
        return bool(self._todo.empty() and self._ended and not self._half_heard
                    and sounds_finished(self.so_far)
                    and asyncio.get_running_loop().time() - self._ended_at >= self.SETTLE_S)

    async def words(self) -> str:
        """Everything said, or "" if any piece of it is missing."""
        async def all_in() -> None:
            while not (self._all_in() or self._settled()):
                self._news.clear()
                with contextlib.suppress(TimeoutError):
                    await asyncio.wait_for(self._news.wait(), 0.1)

        waiting = asyncio.create_task(all_in())
        try:
            done, _ = await asyncio.wait({waiting, self._task}, timeout=self.LAST_S,
                                         return_when=asyncio.FIRST_COMPLETED)
            return " ".join(self._said) if waiting in done else ""
        finally:
            waiting.cancel()
            await self.stop()

    async def stop(self) -> None:
        self._task.cancel()
        with contextlib.suppress(BaseException):
            await asyncio.gather(self._task, return_exceptions=True)
