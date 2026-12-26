"""A locked box for running what a job wrote.

A model's code is somebody else's code. It gets the job's own folder and the
system's programs, read-only; no internet, no home folder, no desktop, a limit on
memory and on time. Everything it started ends when the command does.
"""

from __future__ import annotations

import asyncio
import contextlib
import os
import shutil
import stat
from pathlib import Path

LONGEST_S = 90.0
PAGE_CHECK = Path(__file__).with_name("page_check.mjs")
HEAD, TAIL = 2_000, 5_000
_LIMITS = ("-p", "MemoryMax=1200M", "-p", "MemorySwapMax=256M", "-p", "TasksMax=200", "-p", "CPUWeight=20")


def available() -> bool:
    return bool(shutil.which("bwrap") and shutil.which("systemd-run") and shutil.which("prlimit"))


def _node(home: Path) -> Path | None:
    """The newest Node this person installed for themselves, if any."""
    def age(path: Path) -> tuple[int, ...]:
        return tuple(int(n) if n.isdigit() else 0 for n in path.name.lstrip("v").split("."))
    found = [p for p in (home / ".nvm/versions/node").glob("v*") if (p / "bin/node").is_file()]
    return max(found, key=age, default=None)


def _line(folder: Path, command: str, hide: tuple[str, ...], lend: dict[str, Path], home: Path) -> list[str]:
    node = _node(home)
    line = ["systemd-run", "--user", "--scope", "--quiet", "--collect", *_LIMITS,
            "prlimit", "--fsize=300000000", "--core=0",
            "bwrap", "--unshare-all", "--die-with-parent", "--new-session", "--clearenv",
            "--setenv", "PATH", "/opt/node/bin:/usr/bin" if node else "/usr/bin",
            "--setenv", "HOME", "/tmp", "--setenv", "LANG", "C.UTF-8", "--setenv", "USER", "elaria",
            "--setenv", "MPLBACKEND", "Agg", "--setenv", "PYTHONDONTWRITEBYTECODE", "1",
            "--ro-bind", "/usr", "/usr", "--symlink", "usr/lib64", "/lib64", "--symlink", "usr/lib", "/lib",
            "--symlink", "usr/bin", "/bin", "--symlink", "usr/bin", "/sbin"]
    for path in ("/etc/alternatives", "/etc/ld.so.cache", "/etc/fonts", "/etc/java", "/etc/crypto-policies", "/etc/abrt/plugins/python3.conf"):
        line += ["--ro-bind-try", path, path]
    if node:
        line += ["--ro-bind", str(node), "/opt/node"]
    # A browser for trying out pages: the program only, none of the owner's profile.
    line += ["--ro-bind-try", "/opt/google/chrome", "/opt/google/chrome", "--ro-bind", str(PAGE_CHECK), "/opt/check/page.mjs"]
    line += ["--proc", "/proc", "--dev", "/dev", "--size", "300000000", "--tmpfs", "/tmp",
             "--bind", str(folder), "/work"]
    for inside, real in lend.items():
        line += ["--ro-bind", str(real), f"/work/{inside}"]
    for name in hide:
        if (folder / name).exists():
            line += ["--ro-bind", "/dev/null", f"/work/{name}"]
    return [*line, "--chdir", "/work", "bash", "-c", command]


def sweep(folder: Path) -> None:
    """Remove links out of the folder and anything that isn't a file or folder,
    so nothing the box left behind is followed or waited on out here."""
    root = folder.resolve()
    for here, folders, files in os.walk(folder):
        for name in folders + files:
            path = Path(here, name)
            with contextlib.suppress(OSError):
                mode = path.lstat().st_mode
                if stat.S_ISLNK(mode):
                    inside = False
                    with contextlib.suppress(OSError, RuntimeError):
                        inside = path.resolve().is_relative_to(root)
                    if not inside or name.startswith(".job"):
                        path.unlink()
                elif not (stat.S_ISREG(mode) or stat.S_ISDIR(mode)):
                    path.unlink()


async def run(folder: Path, command: str, *, hide: tuple[str, ...] = (), lend: dict[str, Path] | None = None,
              home: Path | None = None, longest: float = LONGEST_S) -> str:
    """Run one shell command in the box. What it printed, or "Error: ..."."""
    line = _line(folder.resolve(), command, hide, lend or {}, home or Path.home())
    head, tail, size = b"", b"", 0
    runtime = f"/run/user/{os.getuid()}"
    proc = await asyncio.create_subprocess_exec(
        *line, env={"PATH": "/usr/bin", "XDG_RUNTIME_DIR": runtime, "DBUS_SESSION_BUS_ADDRESS": f"unix:path={runtime}/bus"},
        stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT)
    late = False
    try:
        async with asyncio.timeout(longest):
            while part := await proc.stdout.read(65_536):
                size += len(part)
                room = HEAD * 4 - len(head)
                head, part = head + part[:max(room, 0)], part[max(room, 0):]
                tail = (tail + part)[-TAIL * 4:]
            await proc.wait()
    except TimeoutError:
        late = True
    finally:
        if proc.returncode is None:
            with contextlib.suppress(ProcessLookupError):
                proc.kill()
            await proc.wait()
        await asyncio.to_thread(sweep, folder)
    text = (head + tail).decode(errors="replace")
    if size > len(head) + len(tail) or len(text) > HEAD + TAIL:
        text = f"{text[:HEAD]}\n[... {size} bytes in all ...]\n{text[-TAIL:]}"
    text = text.strip()
    if late:
        return f"Error: stopped after {longest:.0f} seconds. It must finish by itself, sooner.\n{text}"
    if proc.returncode:
        killed = " It ran out of memory or was killed." if proc.returncode in (137, 143, -9, -15) else ""
        return f"Error: exit code {proc.returncode}.{killed}\n{text}"
    return text or "It ran and printed nothing."
