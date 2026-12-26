"""What the console's screens show, gathered in one place, and the few buttons on them.

Everything here is read from what she already keeps; nothing is asked of a model.
While the owner isn't alone only counts leave this file: no names, words or facts.
"""
from __future__ import annotations

import contextlib
import hashlib
import json
import re
from datetime import datetime
from pathlib import Path

from .reception import shown

VIEWS = ("chat", "messages", "activity", "plans", "work", "knows", "settings")
#: The bridge reads one line of at most 64 KB.
MOST_BYTES = 48_000


def tag(who: str) -> str:
    """A person's handle on the page: never their number or account."""
    return hashlib.sha256(who.encode()).hexdigest()[:16]


#: Two threads that belong to no guest: the owner and her, and everything sent in the owner's name.
MINE, SAYS = "0", "1"


def _cut(text, most: int) -> str:
    text = " ".join(str(text or "").split())
    return text if len(text) <= most else text[: most - 1] + "…"


def people(reception, chosen: str = "") -> list[dict]:
    if reception is None:
        return []
    with reception._lock:
        kept = sorted(reception.people.items(), key=lambda one: -one[1]["at"])[:20]
        rows = []
        for who, person in kept:
            row = {"id": tag(who), "name": _cut(shown(person), 60), "place": person.get("place") or "WhatsApp",
                   **({"own": _cut(person.get("name"), 60)} if person.get("label") and person.get("name") != person["label"] else {}),
                   "at": person["at"], "asks": [{"text": _cut(a["text"], 200), "at": a.get("at", 0)} for a in person["asks"][-5:]],
                   "last": None}
            turns = [{"who": {"Them": "them", "Tiema": "her"}.get(t["who"], "you"), "text": _cut(t["text"], 600), "at": t.get("at", 0)}
                     for t in person["turns"]]
            if turns:
                row["last"] = {**turns[-1], "text": _cut(turns[-1]["text"], 90)}
            if row["id"] == chosen:
                row["turns"], row["notes"] = turns[-600:], [_cut(n, 120) for n in person.get("notes", [])]
            rows.append(row)
    return rows


def his_answers(reception, most: int = 40) -> list[dict]:
    """What went out as "Sam says: ...", to whom, oldest first."""
    if reception is None:
        return []
    with reception._lock:
        rows = [{"id": tag(who), "name": _cut(shown(person), 60), "place": person.get("place") or "WhatsApp", "text": _cut(t["text"], 600), "at": t.get("at", 0)}
                for who, person in reception.people.items() for t in person["turns"] if t["who"] not in ("Them", "Tiema")]
    return sorted(rows, key=lambda row: row["at"])[-most:]


def between_us(chat) -> list[dict]:
    """Only the owner and her, whichever way it was said."""
    rows = []
    for m in chat:
        with contextlib.suppress(ValueError, TypeError):
            if m["role"] in ("user", "assistant"):
                rows.append({"who": "you" if m["role"] == "user" else "her", "text": _cut(m["text"], 900), "at": datetime.fromisoformat(str(m["ts"])).timestamp(),
                             "where": str(m.get("channel") or "")})
    return rows


def _began(name: str) -> float:
    """A job's folder is named by the moment it began."""
    try:
        return datetime.strptime(name[:17], "%Y-%m-%d %H%M%S").timestamp()
    except ValueError:
        return 0.0


def finished(folder: Path, most: int = 12) -> list[dict]:
    """The latest jobs' folders, by the names she gave them."""
    rows = []
    try:
        found = sorted((p for p in folder.iterdir() if p.is_dir() and not p.is_symlink()), key=lambda p: p.name, reverse=True)
    except OSError:
        return rows
    for path in found[:most]:
        when = re.match(r"(\d{4}-\d\d-\d\d) (\d{6}) (.*)", path.name)
        if not when:
            continue
        try:
            files = sorted(p.name for p in path.iterdir() if p.is_file() and not p.name.startswith("."))
        except OSError:
            continue
        rows.append({"id": tag(path.name), "said": when[3].replace("-", " "),
                     "at": _began(path.name), "files": files[:6], "more": max(0, len(files) - 6)})
    return rows


def folder_of(folder: Path, wanted: str) -> Path | None:
    try:
        return next((p for p in folder.iterdir() if p.is_dir() and not p.is_symlink() and tag(p.name) == wanted), None)
    except OSError:
        return None


def happened(reception, chat, done: list[dict], reminded, most: int = 80) -> list[dict]:
    """One line for each thing that went on, newest last, whichever way it came."""
    rows = []
    if reception is not None:
        with reception._lock:
            for who, person in reception.people.items():
                name, place = _cut(shown(person), 40) or "someone", str(person.get("place") or "WhatsApp").lower()
                rows += [{"at": t["at"], "where": place, "who": {"Them": name, "Tiema": f"tiema to {name}"}.get(t["who"], f"you to {name}"),
                          "text": _cut(t["text"], 240), "id": tag(who)} for t in person["turns"][-most:] if t.get("at")]
    for m in chat:
        with contextlib.suppress(ValueError, TypeError):
            rows.append({"at": datetime.fromisoformat(str(m["ts"])).timestamp(), "where": str(m.get("channel") or "voice"),
                         "who": "you" if m["role"] == "user" else "tiema", "text": _cut(m["text"], 240)})
    rows += [{"at": d["at"], "where": "job", "who": "tiema", "text": d["said"] + (": " + ", ".join(d["files"]) if d["files"] else "")} for d in done]
    rows += [{"at": r["due"], "where": "reminder", "who": "tiema", "text": _cut(r["text"], 160)} for r in reminded]
    return sorted(rows, key=lambda row: row["at"])[-most:]


def build(*, owner: str, company: bool, now: dict, settings: dict | None = None, reminded=(), focus: dict | None, reception=None, reminders=(), lists=None, jobs=(),
          folder: Path | None = None, facts=None, chat=None, view: str = "chat", person: str = "") -> dict:
    waiting = [] if reception is None else reception.waiting()
    board = {"owner": owner, "private": company, "now": now, "settings": settings or {}, "focus": focus,
             "counts": {"asks": len(waiting), "reminders": len(reminders), "jobs": len(jobs)}}
    if company:
        return board
    board["people"] = people(reception, person)
    board["reminders"] = [{"id": r["id"], "due": r["due"], "text": _cut(r["text"], 160), "every": bool(r.get("every"))} for r in list(reminders)[:40]]
    board["lists"] = {_cut(name, 40): [_cut(i, 120) for i in items[:40]] for name, items in list((lists or {}).items())[:10] if items}
    board["jobs"] = [{"number": j.number, "said": _cut(j.said, 160), "doing": _cut(j.doing, 90), "waiting": j.waiting,
                      "began": _began(j.folder.name)} for j in jobs]
    if view in ("work", "activity") and folder is not None:
        running = {j.folder.name for j in jobs}
        board["done"] = [row for row in finished(folder) if row["id"] not in {tag(n) for n in running}]
    if view == "knows" and facts is not None:
        rows = facts()
        board["facts"] = [{"id": int(f["id"]), "kind": str(f.get("kind") or ""), "text": _cut(f["text"], 220)} for f in rows[:150]]
        board["counts"]["facts"] = len(rows)
    if view == "chat" and chat is not None:
        board["chat"] = [{"id": m["id"], "who": "you" if m["role"] == "user" else "her", "text": str(m["text"])[:1200], "at": m["ts"],
                          "channel": str(m.get("channel") or "")} for m in chat(30) if m["role"] in ("user", "assistant")]
    if view == "messages":
        ours, sent = between_us(chat(40) if chat else []), his_answers(reception)
        board["own"] = {"mine": ours if person == MINE else ours[-1:], "says": sent if person == SAYS else sent[-1:]}
    if view == "activity":
        board["happened"] = happened(reception, chat(60) if chat else [], board.pop("done", []), reminded() if reminded else [])
    # Too much for one line on the wire: the least looked-at goes first.
    while len(json.dumps(board)) > MOST_BYTES:
        thread = next((p for p in board["people"] if len(p.get("turns", ())) > 4), None)
        if len(board.get("facts", ())) > 10:
            board["facts"] = board["facts"][: len(board["facts"]) * 2 // 3]
        elif len(board.get("happened", ())) > 10:
            board["happened"] = board["happened"][len(board["happened"]) // 4:]
        elif len(board.get("chat", ())) > 6:
            board["chat"] = board["chat"][len(board["chat"]) // 3:]
        elif max(map(len, board.get("own", {}).values()), default=0) > 6:
            board["own"] = {name: rows[len(rows) // 3:] if len(rows) > 6 else rows for name, rows in board["own"].items()}
        elif thread:
            thread["turns"], thread["earlier"] = thread["turns"][len(thread["turns"]) // 6 or 1:], True
        elif len(board["people"]) > 4:
            board["people"].pop()
        else:
            board["lists"], board["done"] = {}, []
            break
    return board
