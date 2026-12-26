"""Her WhatsApp number, from the laptop's side.

A small service on Cloudflare (`src/alive`) answers the number day and night.
While the laptop is on, this collects what the owner wrote and does it, if it is
on the short list below, and chats when it is only chat; the rest waits for a
yes at the laptop. A phone can be
lost or borrowed, so it never opens, sends, deletes or reads out files.
"""

from __future__ import annotations

import json
import re
import time
from datetime import UTC, datetime
from pathlib import Path

from alive.link import LinkBackend, keys
from alive.sync import SyncRemoteUnreachable

from . import helper, tooluse, workings
from .alive_sync import AliveSyncConfig, AliveSyncState, ingest, prune_remote
from .journal_log import log_event
from .reception import URGENT, shown

#: Kinds of `desk.Step` a WhatsApp message may use without a yes.
FROM_THE_PHONE = frozenset({"remind", "reminders", "reminded"})
#: And these about the laptop: a number each, nothing of the owner's.
_LAPTOP = frozenset({"battery", "storage", "memory", "heat", "slow"})
_TRY_AGAIN = "My brain didn't answer just now. Try me again in a minute."
_WAITS = "I don't do that from a phone. It's waiting: say \"do what I sent\" at the laptop."
_SENT = (r"\W*(?:please\s+|can\s+you\s+)?{}\s+(?:the\s+(?:thing|request|message)s?|what|whatever|that\s+thing)\s+(?:that\s+)?i\s+"
         r"(?:just\s+)?(?:sent|send|messaged|texted|whatsapped|asked)(?:\s+(?:to\s+)?you)?"
         r"(?:\s+(?:on|from|over|through|via)\s+(?:my\s+)?(?:whatsapp|phone))?\W*")
_DO, _FORGET = (re.compile(_SENT.format(v), re.I) for v in (r"(?:do|run|go\s+ahead\s+with)", r"(?:forget|cancel|drop|ignore)"))


def held_request(text: str, store) -> tuple[str | None, str | None]:
    """(the newest request kept from WhatsApp, to be done now; or an answer about it)."""
    do = _DO.fullmatch(text)
    if not do and not _FORGET.fullmatch(text):
        return None, None
    kept = [(job["id"], body) for job in store.list_cloud_jobs("awaiting_approval", 500)
            if (body := json.loads(job["payload_json"]).get("alive_envelope", {}).get("body"))]
    if not kept:
        return None, "Nothing from WhatsApp is waiting."
    number, body = kept[-1]
    store.update_cloud_job(number, status="done" if do else "cancelled")
    return (body, None) if do else (None, f"Dropped: {body[:120]}")


def _fine(step) -> bool:
    return step.kind in FROM_THE_PHONE or (step.kind == "laptop" and step.args.get("do") in _LAPTOP)


def _late(sent_at, most_s: float = 900) -> bool:
    try:
        sent = datetime.fromisoformat(str(sent_at).replace("Z", "+00:00"))
        return (datetime.now(UTC) - sent).total_seconds() > most_s
    except (ValueError, TypeError):
        return True


class PhoneLine:
    def __init__(self, url: str, key_file: Path, state_dir: Path, *, desk, queue, store, backend=None, chat=None,
                 reception=None, owner_texts: bool = True, console=None):
        held = keys(key_file)
        self.desk, self.queue, self.store = desk, queue, store
        #: Answers what is only conversation; None keeps it all for the laptop.
        self.chat = chat
        self.reception, self.owner_texts = reception, owner_texts
        #: (what was said, message id) -> the reply, with everything voice can do; None keeps to the short list.
        self.console = console
        self.backend = backend or LinkBackend(url, held.get("ALIVE_MAC_KEY", ""))
        self.config = AliveSyncConfig(
            state_dir=state_dir, mac_key=held.get("ALIVE_MAC_KEY", ""),
            from_hash_salt=held.get("ALIVE_FROM_HASH_SALT", ""), owner_e164=held.get("ALIVE_OWNER_E164", ""))
        self.state_dir = state_dir
        #: What the service last said its inbox looked like; None when it can't say.
        self._mark: str | None = ""
        self._listed = 0.0

    @property
    def waits(self) -> bool:
        """The service holds the question open, so there is no need to pause between them."""
        return bool(self._mark)

    def _anything_new(self, state) -> bool:
        mark = self._mark
        if mark is not None and hasattr(self.backend, "wait"):
            mark = self.backend.wait(mark)
            # Look for itself now and then, in case something slipped by.
            if mark is not None and mark == self._mark and time.monotonic() - self._listed < 120:
                return False
        new = any(not state.already_seen(name) for name in self.backend.list("inbox"))
        if not new:
            self._mark, self._listed = mark, time.monotonic()
        return new      # the mark is kept only once everything has been collected

    def tick(self) -> list[dict]:
        """Collect once and act. Returns what to tell the owner at the laptop."""
        state = AliveSyncState(self.state_dir)      # its database belongs to this thread
        try:
            if not self._anything_new(state):
                return []
            got = ingest(self.backend, self.queue, self.config, state, owner_texts=self.owner_texts)
            told = [self._answer(item) for item in got.queued]
            if self.reception is not None:
                told += self._guests(got.guests)
            else:
                told += [{"kind": "plan", "text": "Someone left you a plan on WhatsApp.", "plan": p} for p in got.proposals]
            try:
                prune_remote(self.backend, self.config, state)
            except Exception as exc:        # tidying can wait
                log_event("phone.prune", level="warn", detail=type(exc).__name__)
            return told
        finally:
            state.close()

    def _guests(self, items: list[dict]) -> list[dict]:
        """One answer to each person, however many messages they sent in a row."""
        told, people = [], {}
        for item in items:
            people.setdefault(item["who"], []).append(item)
        for who, wrote in people.items():
            last = wrote[-1]
            texts = [i["said"].strip()[:2000] or "(sent something that isn't text, which you can't open)" for i in wrote]
            waiting = [i for i in wrote if i["waiting"]]
            try:
                reply, new = self.reception.hear(who, texts, last["name"], answered=not waiting and (last.get("replied") or "I'll pass that on to him."), to=(last["to"], last["id"]))
                sent = self._write_to(last["to"], last["id"], reply, ids=[i["id"] for i in waiting]) if reply else None
                log_event("phone.guest", verdict="noted" if sent is None else "answered" if sent else "not sent",
                          detail=f"messages={len(wrote)} new_question={new}")
                if new:
                    told.append({"kind": "guest", **({"urgent": True} if reply == URGENT else {})})
            except Exception as exc:        # one person's trouble must not cost the next their answer
                log_event("phone.guest", level="warn", verdict="failed", detail=type(exc).__name__)
        return told

    def _write_to(self, to: str, mid: str, text: str, ids=(), key: str = "") -> bool:
        for left in (1, 0):
            try:
                if not to:
                    raise ValueError("no way to write to them")
                if to == "line":        # the number the line belongs to
                    self.backend.say(text, key=key or mid)
                    return True
                return self.backend.answer(text, to=to, mid=mid, key=key or mid, ids=ids)
            except SyncRemoteUnreachable:
                if not left:
                    raise
        return False

    def tell(self, who: str, words: str) -> str:
        """The owner's own answer to someone waiting, as they said it."""
        person = self.reception.people[who]
        name, (to, mid) = shown(person) or "them", person.get("to") or ("", "")
        try:
            gone = self._write_to(to, mid, f"{self.reception.owner} says: {words}", key=f"{mid}:{len(person['turns'])}:{int(person['at'])}")
        except Exception as exc:
            log_event("phone.tell", level="warn", verdict="not sent", detail=type(exc).__name__)
            return (f"That didn't reach {name}. WhatsApp only lets me write within a day of their last message, "
                    "or the line may be down. I kept their question.")
        if gone:
            self.reception.told(who, words)
        return f"Told {name} on WhatsApp: {words}" if gone else f"That didn't reach {name}."

    def _at_the_console(self, item: dict, said: str) -> dict:
        ok, key = True, str(item["id"])
        if item.get("forwarded"):
            reply = "That's a forwarded message, so I haven't acted on it. Tell me yourself if you want something done with it."
        elif _late(item.get("sent_at")):
            reply = f"You sent this a while ago, while the laptop was off, so I haven't done it: \"{said[:120]}\". Send it again if you still want it."
        else:
            try:
                reply = self.console(said, key) or _TRY_AGAIN
            except Exception as exc:
                log_event("phone.console", level="error", detail=type(exc).__name__)
                reply, ok = "Something went wrong with that. Check before asking me again.", False
        self.store.update_cloud_job(item["job_id"], status="done" if ok else "failed")
        log_event("phone.message", verdict="console", detail=f"job={item['job_id']}")
        try:
            self.backend.say(reply, key=key)
        except Exception as exc:
            log_event("phone.reply", level="warn", verdict="not sent", detail=type(exc).__name__)
        return {"kind": "console", "text": reply, "said": said}

    def _answer(self, item: dict) -> dict:
        said = str(item["body"]).strip()
        if self.console is not None:
            return self._at_the_console(item, said)
        # "Tomorrow at 9" read a day late would be set for the wrong day.
        steps = (None if item["suspected_injection"] or len(said) > 300 or _late(item.get("sent_at"))
                 else self.desk.parse(said))
        done = bool(steps) and all(_fine(step) for step in steps)
        talk = None if done else self._talk(said, item)
        if done:
            result = self.desk.perform(steps, ordered=True)
            reply = result.text
            if result.asked:        # the answer would come in as a new message
                self.desk.drop_question()
                reply = "Tell me in one message, with the time, like: remind me to call home at 5pm."
            self.store.update_cloud_job(item["job_id"], status="done" if result.ok else "failed")
        elif talk is not None:
            reply = talk
            self.store.update_cloud_job(item["job_id"], status="done")
        else:
            reply = _WAITS
        kind = "done" if done else "chat" if talk is not None else "waits"
        log_event("phone.message", verdict=kind, detail=f"job={item['job_id']}")
        try:
            self.backend.say(reply, key=str(item["id"]))
        except Exception as exc:
            log_event("phone.reply", level="warn", verdict="not sent", detail=type(exc).__name__)
        return {"kind": kind, "text": reply, "said": said}

    def _talk(self, said: str, item: dict) -> str | None:
        """An answer to what is only conversation; None when it asks for something."""
        if (self.chat is None or item["suspected_injection"] or len(said) > 1500 or self.desk.parse(said)
                or helper.is_job(said) or tooluse.sounds_like_a_job(said)):
            return None
        if (sum_ := workings.solve(said)) is not None:
            return sum_
        try:
            return self.chat(said) or _TRY_AGAIN
        except Exception as exc:
            log_event("phone.chat", level="warn", detail=type(exc).__name__)
            return _TRY_AGAIN
