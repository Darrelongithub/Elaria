"""Her own Instagram account: people message her there like they would a friend.

This laptop asks Meta's official API what is new and answers through it, so there
is no server in between and the key never leaves the machine. She can only write
to someone within a day of their last message, and never first. While the laptop
is off nobody is answered; she catches up when it is back.

What she says comes from `reception.py`, which is also what keeps the owner's
life out of it.
"""

from __future__ import annotations

import http.client
import json
import os
import re
import time
from datetime import UTC, datetime
from pathlib import Path
from urllib.parse import urlencode

from .journal_log import log_event
from .reception import URGENT, Silent, shown

HOST, VERSION = "graph.instagram.com", "v27.0"
KEY = "INSTAGRAM_TOKEN"
#: Meta allows a day; a little less, so an answer is never refused at the door.
WINDOW_S = 23 * 3600
RENEW_S = 7 * 86400
#: Enough for a long chat, few enough that nobody can use up the free models.
PER_PERSON_HOUR, PER_DAY = 60, 400
TIRED = "Okay I need a breather, my brain's overheating 😅 Give me an hour."


class InstagramError(RuntimeError):
    def __init__(self, status: int, code: int = 0):
        super().__init__(f"Instagram said no: {status}/{code}")
        self.status, self.code = status, code

    @property
    def signed_out(self) -> bool:
        return self.code == 190 or self.status == 401


def token_from(path: Path) -> str:
    try:
        found = re.search(rf"^{KEY}=(\S+)$", Path(path).read_text(), re.M)
    except OSError:
        return ""
    return found[1] if found else ""


def keep_token(path: Path, token: str) -> None:
    if not re.fullmatch(r"[\w.|~-]{30,1000}", token):
        raise ValueError("that doesn't look like an Instagram token")
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fresh = path.with_suffix(".new")
    fresh.unlink(missing_ok=True)
    with os.fdopen(os.open(fresh, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w") as out:
        out.write(f"{KEY}={token}\n")
    fresh.replace(path)


class Graph:
    """The few calls she needs. Nothing here can post, follow, like or delete."""

    def __init__(self, token: str, *, dial=http.client.HTTPSConnection, timeout_s: float = 15):
        self._token, self._dial, self._timeout, self._line = token, dial, timeout_s, None

    def _ask(self, method: str, path: str, query: dict | None = None, body: dict | None = None, *, versioned: bool = True) -> dict:
        target = (f"/{VERSION}" if versioned else "") + path + (f"?{urlencode(query)}" if query else "")
        headers = {"Authorization": f"Bearer {self._token}", "User-Agent": "assistant"}
        data = None
        if body is not None:
            data, headers["Content-Type"] = json.dumps(body).encode(), "application/json"
        used = self._line is not None
        try:
            return self._once(method, target, data, headers)
        except (http.client.RemoteDisconnected, BrokenPipeError, ConnectionResetError):
            # An idle line hung up. Only a question may be asked twice.
            if not used or method != "GET":
                raise
            return self._once(method, target, data, headers)

    def _once(self, method, target, data, headers) -> dict:
        if self._line is None:
            self._line = self._dial(HOST, timeout=self._timeout)
        try:
            self._line.request(method, target, data, headers)
            reply = self._line.getresponse()
            raw = reply.read()
        except BaseException:
            self.close()
            raise
        try:
            got = json.loads(raw or b"{}")
        except ValueError:
            got = {}
        got = got if isinstance(got, dict) else {}
        if reply.status != 200:
            error = got.get("error")
            raise InstagramError(reply.status, int((error or {}).get("code") or 0) if isinstance(error, dict) else 0)
        return got

    def close(self) -> None:
        if self._line is not None:
            self._line.close()
            self._line = None

    def me(self) -> str:
        got = self._ask("GET", "/me", {"fields": "user_id,username"})
        got = got["data"][0] if isinstance(got.get("data"), list) and got["data"] else got
        return str(got.get("username") or "")

    def conversations(self) -> list[tuple[str, str]]:
        got = self._ask("GET", "/me/conversations", {"platform": "instagram", "fields": "id,updated_time", "limit": 25})
        return [(str(c["id"]), str(c.get("updated_time") or "")) for c in got.get("data") or [] if c.get("id")]

    def messages(self, conversation: str) -> list[dict]:
        got = self._ask("GET", f"/{conversation}", {"fields": "messages.limit(20){id,created_time,from,message}"})
        return list(reversed((got.get("messages") or {}).get("data") or []))

    def write(self, to: str, text: str) -> None:
        self._ask("POST", "/me/messages", body={"recipient": {"id": to}, "message": {"text": text}})

    def typing(self, to: str) -> None:
        self._ask("POST", "/me/messages", body={"recipient": {"id": to}, "sender_action": "typing_on"})

    def renewed(self) -> str:
        """A fresh key for another 60 days. Meta takes the old one only in the address."""
        got = self._ask("GET", "/refresh_access_token", {"grant_type": "ig_refresh_token", "access_token": self._token}, versioned=False)
        return str(got.get("access_token") or "")


def _when(stamp) -> float:
    try:
        return datetime.fromisoformat(re.sub(r"([+-]\d\d)(\d\d)$", r"\1:\2", str(stamp).replace("Z", "+00:00"))).astimezone(UTC).timestamp()
    except ValueError:
        try:
            return float(stamp)
        except (TypeError, ValueError):
            return 0.0


def bubbles(reply: str) -> list[str]:
    """A friend sends two short messages, not one with a line break. Meta takes 1,000 bytes each."""
    parts = [" ".join(p.split()) for p in str(reply).split("\n") if p.strip()]
    if len(parts) > 3:
        parts = [*parts[:2], " ".join(parts[2:])]
    return [p.encode()[:990].decode(errors="ignore") for p in parts]


class InstaLine:
    def __init__(self, key_file: Path, state_file: Path, *, reception, graph=Graph, now=time.time, sleep=time.sleep):
        self.key_file, self.state_file, self.reception = Path(key_file), Path(state_file), reception
        self._make, self.now, self.sleep = graph, now, sleep
        self.graph, self._key, self.name = None, "", ""
        #: conversation -> the newest message seen last time: they may still be typing.
        self._settling: dict[str, str] = {}
        #: conversation -> (newest message, the reply, tries): written, but not known to have arrived.
        self._unsent: dict[str, tuple[str, str, int]] = {}
        #: conversation -> (tries, not before) while no model answers.
        self._quiet: dict[str, tuple[int, float]] = {}
        self._sent: list[tuple[float, str]] = []
        try:
            self.state = json.loads(self.state_file.read_text())
        except (OSError, ValueError):
            self.state = {}
        self.state.setdefault("since", now())       # what was there before her is not hers to answer
        self.state.setdefault("seen", {})

    def _save(self) -> None:
        self.state_file.parent.mkdir(parents=True, exist_ok=True)
        fresh = self.state_file.with_suffix(".new")
        with os.fdopen(os.open(fresh, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w") as out:
            json.dump(self.state, out)
        fresh.replace(self.state_file)

    @property
    def busy(self) -> bool:
        """Someone is in the middle of a chat."""
        return bool(self._settling or self._unsent or self._sent and self.now() - self._sent[-1][0] < 300)

    def ready(self) -> bool:
        """Is there a key? It may be added while she is running."""
        token = token_from(self.key_file)
        if token != self._key:
            self._key, self.name = token, ""
            self.graph = self._make(token) if token else None
        return self.graph is not None

    def _renew(self) -> None:
        if self.now() - self.state.get("renewed", 0) < RENEW_S:
            return
        first = "renewed" not in self.state
        self.state["renewed"] = self.now()
        self._save()
        if first:                   # Meta won't renew one younger than a day
            return
        try:
            if token := self.graph.renewed():
                keep_token(self.key_file, token)
                log_event("insta.key", verdict="renewed")
        except (InstagramError, OSError, http.client.HTTPException, ValueError) as exc:
            self.state["renewed"] = self.now() - RENEW_S + 86400       # again tomorrow; it lasts 60 days
            log_event("insta.key", level="warn", verdict="not renewed", detail=type(exc).__name__)

    def tick(self) -> list[dict]:
        """Look once and answer. Returns what to tell the owner."""
        if not self.ready():
            return []
        self._renew()
        if not self.ready():
            return []
        self.name = self.name or self.graph.me().casefold()
        if not self.name:           # without it her own messages would look like theirs
            raise InstagramError(200)
        told, listed = [], self.graph.conversations()
        for conversation, stamp in listed:
            if stamp and self.state["seen"].get(conversation) == stamp:
                continue
            try:
                news, settled = self._answer(conversation)
            except InstagramError as exc:
                if exc.signed_out:
                    raise
                log_event("insta.guest", level="warn", verdict="failed", detail=str(exc))
                continue
            told += news
            if settled:
                self.state["seen"][conversation] = stamp
                self._save()
        if len(self.state["seen"]) > 200:
            keep = dict(listed)
            self.state["seen"] = {k: v for k, v in self.state["seen"].items() if k in keep}
        return told

    def _answer(self, conversation: str) -> tuple[list[dict], bool]:
        """(news for the owner, whether this conversation needs no more looking at)."""
        new: list[dict] = []
        for message in self.graph.messages(conversation):
            if str((message.get("from") or {}).get("username") or "").casefold() == self.name:
                new = []            # she, or the owner by hand, answered what came before
            else:
                new.append(message)
        floor = max(self.now() - WINDOW_S, self.state["since"])
        new = [m for m in new if _when(m.get("created_time")) >= floor]
        if not new:
            self._settling.pop(conversation, None)
            self._unsent.pop(conversation, None)
            return [], True
        last, sender = str(new[-1].get("id") or ""), new[-1].get("from") or {}
        to, name = str(sender.get("id") or ""), str(sender.get("username") or "")
        if not to:
            return [], True
        kept = self._unsent.get(conversation)
        if kept and kept[0] == last:
            if kept[2] >= 3:
                log_event("insta.guest", level="warn", verdict="gave up")
                return [], True
            self._send(conversation, to, last, kept[1], kept[2] + 1)
            return [], False
        if self._settling.get(conversation) != last:
            self._settling[conversation] = last
            return [], False        # one more look: people write in bursts
        tries, not_before = self._quiet.get(conversation, (0, 0.0))
        if self.now() < not_before:
            return [], False
        if (tired := self._tired(to)) is not None:
            if tired:
                self._send(conversation, to, last, tired, 1)
            return [], True
        try:
            self.graph.typing(to)
        except (InstagramError, OSError, http.client.HTTPException):
            pass                    # only a nicety
        texts = [str(m.get("message") or "").strip()[:2000] or "(sent something that isn't text, which you can't open)" for m in new]
        try:
            reply, asks = self.reception.hear(f"ig:{to}", texts, name, to=(to, last), place="Instagram", patient=tries < 4)
        except Silent:              # the free models are used up for a minute; a friend may take one to answer
            self._quiet[conversation] = (tries + 1, self.now() + 10 * 2 ** tries)
            return [], False
        self._quiet.pop(conversation, None)
        if reply:
            self._send(conversation, to, last, reply, 1)
        log_event("insta.guest", verdict="answered", detail=f"messages={len(new)} new_question={asks}")
        return ([{"kind": "guest", **({"urgent": True} if reply == URGENT else {})}] if asks else []), not reply

    def _tired(self, to: str) -> str | None:
        """None: carry on. Otherwise what to say about it, "" once it has been said."""
        now = self.now()
        self._sent = [s for s in self._sent if now - s[0] < 86400]
        theirs = [s for s in self._sent if s[1] == to and now - s[0] < 3600]
        if len(theirs) < PER_PERSON_HOUR and len(self._sent) < PER_DAY:
            return None
        return TIRED if len(theirs) == PER_PERSON_HOUR and len(self._sent) < PER_DAY else ""

    def _send(self, conversation: str, to: str, last: str, reply: str, tries: int) -> None:
        """If the line drops halfway, the next look shows whether it arrived."""
        self._unsent[conversation] = (last, reply, tries)
        for n, part in enumerate(bubbles(reply)):
            if n:
                self.sleep(min(2.5, .6 + len(part) * .02))
            self.graph.write(to, part)
        self._sent.append((self.now(), to))
        self._unsent.pop(conversation, None)
        self._settling.pop(conversation, None)

    def tell(self, who: str, words: str) -> str:
        """The owner's own answer to someone waiting, as they said it."""
        person = self.reception.people[who]
        name, to = shown(person) or "them", (person.get("to") or ("", ""))[0]
        try:
            if not to or not self.ready():
                raise ValueError("no way to write to them")
            self.graph.write(to, f"{self.reception.owner} says: {words}")
        except (InstagramError, OSError, http.client.HTTPException, ValueError) as exc:
            log_event("insta.tell", level="warn", verdict="not sent", detail=type(exc).__name__)
            return (f"That didn't reach {name}. Instagram only lets me write within a day of their last message, "
                    "or the line may be down. I kept their question.")
        self.reception.told(who, words)
        return f"Told {name} on Instagram: {words}"


def by_hand(do: str, key_file: Path, enabled: bool, *, graph=Graph, ask=None) -> int:
    """`assist instagram connect`: paste the key once, unseen. It is checked before it is kept."""
    token = token_from(key_file)
    if do == "connect":
        if ask is None:
            from getpass import getpass as ask
        try:
            token = "".join(ask("Paste the Instagram token (it stays hidden), then Enter: ").split())
        except (EOFError, KeyboardInterrupt):
            print("\nNothing changed.")
            return 1
    if not token:
        print("Instagram isn't connected. Run: assist instagram connect")
        return 1
    try:
        line = graph(token)
        name = line.me()
        chats = len(line.conversations())
        if do == "connect":
            keep_token(key_file, token)
    except InstagramError as exc:
        print("Instagram doesn't accept that key. Make a new one in Meta's dashboard." if exc.signed_out else
              f"Instagram answered with an error ({exc.status}/{exc.code}). Check that the key was made with the messages permission.")
        return 1
    except (OSError, http.client.HTTPException, ValueError) as exc:
        print(f"That didn't work: {exc if isinstance(exc, ValueError) else type(exc).__name__}. Nothing was changed.")
        return 1
    print(f"Connected as @{name}. Conversations I can see: {chats}.")
    print("She answers new messages from now on." if enabled else "Not answering yet: set enabled = true under [instagram_line], then restart her.")
    return 0
