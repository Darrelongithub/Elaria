"""She stops when told to, even with a question still held open."""
import subprocess
import sys
import textwrap
import time


def _run(body: str) -> tuple[subprocess.CompletedProcess, float]:
    began = time.monotonic()
    done = subprocess.run([sys.executable, "-c", textwrap.dedent(body)], capture_output=True, text=True, timeout=40, check=False)
    return done, time.monotonic() - began


_START = """
    import asyncio, sys, time
    from assistant import daemon
    began = time.monotonic()
    class Fake:
        async def run(self):
            asyncio.get_running_loop().run_in_executor(None, time.sleep, HELD)
            await asyncio.sleep(0.1)
            print("closed", flush=True)
    async def go():
        await daemon._run_and_leave(Fake())
        print("left by itself", flush=True)
"""


def test_a_held_question_does_not_keep_her():
    done, _ = _run(_START.replace("HELD", "15") + "    asyncio.run(go())\n")
    assert done.returncode == 0 and "closed" in done.stdout and "left by itself" not in done.stdout


def test_with_nothing_held_she_ends_the_ordinary_way():
    done, _ = _run(_START.replace("HELD", "0") + "    asyncio.run(go())\n")
    assert done.returncode == 0 and "left by itself" in done.stdout


def test_a_failed_start_is_still_an_error():
    done, _ = _run("""
        import asyncio
        from assistant import daemon
        class Fake:
            async def run(self): raise RuntimeError("two of us")
        asyncio.run(daemon._run_and_leave(Fake()))
    """)
    assert done.returncode == 1 and "two of us" in done.stderr
