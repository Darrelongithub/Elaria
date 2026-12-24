"""Her WhatsApp number, from the laptop's side.

A small service on Cloudflare (`src/alive`) answers the number day and night.
While the laptop is on, this collects what the owner wrote and does it, if it is
on the short list below; the rest waits for a yes at the laptop. A phone can be
lost or borrowed, so it never opens, sends, deletes or reads out files.
"""

from __future__ import annotations

import json
import re
from datetime import UTC, datetime
from pathlib import Path

from alive.link import LinkBackend, keys

from .alive_sync import AliveSyncConfig, AliveSyncState, ingest, prune_remote
from .journal_log import log_event

#: Kinds of `desk.Step` a WhatsApp message may use without a yes.
FROM_THE_PHONE = frozenset({"remind", "reminders", "reminded"})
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


def _late(sent_at, most_s: float = 900) -> bool:
    try:
        sent = datetime.fromisoformat(str(sent_at).replace("Z", "+00:00"))
        return (datetime.now(UTC) - sent).total_seconds() > most_s
    except (ValueError, TypeError):
        return True


class PhoneLine:
    def __init__(self, url: str, key_file: Path, state_dir: Path, *, desk, queue, store, backend=None):
        held = keys(key_file)
        self.desk, self.queue, self.store = desk, queue, store
        self.backend = backend or LinkBackend(url, held.get("ALIVE_MAC_KEY", ""))
        self.config = AliveSyncConfig(
            state_dir=state_dir, mac_key=held.get("ALIVE_MAC_KEY", ""),
            from_hash_salt=held.get("ALIVE_FROM_HASH_SALT", ""), owner_e164=held.get("ALIVE_OWNER_E164", ""))
        self.state_dir = state_dir

    def tick(self) -> list[dict]:
        """Collect once and act. Returns what to tell the owner at the laptop."""
        state = AliveSyncState(self.state_dir)      # its database belongs to this thread
        try:
            # Reading first keeps an idle round to one request.
            if not any(not state.already_seen(name) for name in self.backend.list("inbox")):
                return []
            got = ingest(self.backend, self.queue, self.config, state)
            told = [self._answer(item) for item in got.queued]
            told += [{"kind": "plan", "text": "Someone left you a plan on WhatsApp.", "plan": p} for p in got.proposals]
            try:
                prune_remote(self.backend, self.config, state)
            except Exception as exc:        # tidying can wait
                log_event("phone.prune", level="warn", detail=type(exc).__name__)
            return told
        finally:
            state.close()

    def _answer(self, item: dict) -> dict:
        said = str(item["body"]).strip()
        # "Tomorrow at 9" read a day late would be set for the wrong day.
        steps = (None if item["suspected_injection"] or len(said) > 300 or _late(item.get("sent_at"))
                 else self.desk.parse(said))
        done = bool(steps) and all(step.kind in FROM_THE_PHONE for step in steps)
        if done:
            result = self.desk.perform(steps, ordered=True)
            reply = result.text
            if result.asked:        # the answer would come in as a new message
                self.desk.drop_question()
                reply = "Tell me in one message, with the time, like: remind me to call home at 5pm."
            self.store.update_cloud_job(item["job_id"], status="done" if result.ok else "failed")
        else:
            reply = _WAITS
        log_event("phone.message", verdict="done" if done else "waits", detail=f"job={item['job_id']}")
        try:
            self.backend.say(reply, key=str(item["id"]))
        except Exception as exc:
            log_event("phone.reply", level="warn", verdict="not sent", detail=type(exc).__name__)
        return {"kind": "done" if done else "waits", "text": reply, "said": said}
