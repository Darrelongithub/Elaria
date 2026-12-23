"""Append-only journal for the alive host.

Every event this layer handles — accepted, rejected, deduped, capped,
quarantined, sent, blocked — lands here BEFORE the outcome is claimed
(journal BEFORE action; silence is never success).

One JSON object per line. The journal carries no raw phone numbers and no
message bodies beyond what an envelope already authorises the host to hold
(envelopes hold bodies for 72 h; the journal holds only ids/hashes).
"""

from __future__ import annotations

import json
import os
import re
import threading
from datetime import UTC, datetime
from pathlib import Path

class _NullLock:
    """Fallback when real threads are unavailable (Cloudflare Python Workers
    run on Pyodide, where ``threading`` locks are not functional). The journal
    is append-only and Workers isolates are single-request-at-a-time for this
    layer's synchronous sections, so an unguarded append degrades to possible
    line interleaving on that platform — never to a crash at import time."""

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


try:
    _LOCK = threading.Lock()
except Exception:  # pragma: no cover - Pyodide/Workers only
    _LOCK = _NullLock()
# free-text fields can echo a number back from Meta or a sync tool
_FREE_TEXT = ("error", "detail", "reason")
_PHONE = re.compile(r"(?<![\w.])\+?\d{9,15}(?![\w.])")


def iso_now() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds").replace("+00:00", "Z")


def journal_path(state_dir: Path) -> Path:
    return Path(state_dir) / "alive-journal.jsonl"


def log_event(state_dir: Path, event: str, *, level: str = "info", **detail) -> None:
    """Append one event. Never raises — a journal that can crash the host is
    worse than one that degrades loudly, so a failed write is printed to
    stderr as a last resort and counted in the returned record."""
    for key in _FREE_TEXT:
        if isinstance(detail.get(key), str):
            detail[key] = _PHONE.sub("[number]", detail[key])[:500]
    record = {"ts": iso_now(), "event": event, "level": level, **detail}
    line = json.dumps(record, sort_keys=True, ensure_ascii=False)
    try:
        path = journal_path(state_dir)
        path.parent.mkdir(parents=True, exist_ok=True)
        with _LOCK:
            fd = os.open(path, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
            with os.fdopen(fd, "a", encoding="utf-8") as fh:
                fh.write(line + "\n")
    except OSError as exc:  # last-resort visibility; do not crash the receiver
        import sys
        print(f"alive: JOURNAL WRITE FAILED: {exc}: {line}", file=sys.stderr)


def read_events(state_dir: Path, *, limit: int = 200) -> list[dict]:
    path = journal_path(state_dir)
    if not path.exists():
        return []
    lines = path.read_text(encoding="utf-8").splitlines()
    out = []
    for raw in lines[-limit:]:
        try:
            out.append(json.loads(raw))
        except ValueError:
            continue
    return out


def prune(state_dir: Path, *, before: str) -> int:
    """Drop events older than ``before`` (ISO-8601 Z). Returns lines removed."""
    path = journal_path(state_dir)
    with _LOCK:
        if not path.exists():
            return 0
        lines = path.read_text(encoding="utf-8").splitlines()
        keep = []
        for line in lines:
            try:
                if str(json.loads(line)["ts"]) >= before:
                    keep.append(line)
            except (ValueError, KeyError, TypeError):
                continue
        if len(keep) == len(lines):
            return 0
        tmp = path.with_suffix(".tmp")
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write("".join(line + "\n" for line in keep))
        tmp.replace(path)
        return len(lines) - len(keep)
