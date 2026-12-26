"""The laptop's side of `cf_link`: the sync backend `alive_sync` already expects,
speaking to the Worker directly, so no storage account or extra tool is needed."""

from __future__ import annotations

import base64
import http.client
import json
import re
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

from .cf_link import HEADER, PATH, signature
from .sync import SyncError, SyncRemoteUnreachable


def keys(path: Path) -> dict[str, str]:
    """What `scripts/whatsapp_keys.py` saved; empty if it never ran."""
    try:
        return dict(re.findall(r"^(\w+)=(.*)$", path.read_text(), re.M))
    except OSError:
        return {}


class _KeptOpen:
    """Connections kept between questions: dialling again was over half of every
    one (0.53 s against 0.21 s, 2026-12-26), and an answer takes four or five."""

    IDLE_S, MOST = 50.0, 3

    def __init__(self, dial=http.client.HTTPSConnection):
        self._dial, self._lock, self._idle = dial, threading.Lock(), []

    def _take(self, host: str):
        with self._lock:
            while self._idle:
                line, last = self._idle.pop()
                if time.monotonic() - last < self.IDLE_S:
                    return line, True
                line.close()
        return self._dial(host), False

    def __call__(self, url: str, body: bytes, headers: dict, timeout: float) -> bytes:
        to = urllib.parse.urlsplit(url)
        while True:
            line, used = self._take(to.netloc)
            line.timeout = timeout
            if getattr(line, "sock", None) is not None:
                line.sock.settimeout(timeout)
            try:
                line.request("POST", to.path, body, headers)
                reply = line.getresponse()
                got = reply.read()
            except (ConnectionError, http.client.HTTPException) as exc:
                line.close()
                if used:            # hung up while it lay idle: nothing was heard
                    continue
                raise exc if isinstance(exc, OSError) else OSError(type(exc).__name__) from exc
            except BaseException:
                line.close()
                raise
            if reply.will_close:
                line.close()
            else:
                with self._lock:
                    if len(self._idle) < self.MOST:
                        self._idle.append((line, time.monotonic()))
                        line = None
                if line is not None:
                    line.close()
            if reply.status != 200:
                raise urllib.error.HTTPError(url, reply.status, "", None, None)
            return got


class LinkBackend:
    name, is_fixture = "worker", False
    HELD_S = 11.0

    def __init__(self, url: str, mac_key: str, *, opener=None, timeout_s: float = 20):
        if not url.startswith("https://") or len(mac_key) < 16:
            raise SyncError("the WhatsApp line needs its https address and key")
        self.url, self._key, self._open, self.timeout_s = url.rstrip("/") + PATH, mac_key, opener, timeout_s
        self._kept = _KeptOpen()

    def _ask(self, do: str, **more) -> dict:
        body = json.dumps({"do": do, "at": time.time(), **more}).encode()
        headers = {HEADER: signature(body, self._key), "Content-Type": "application/json", "User-Agent": "Elaria"}
        # A held question comes back within eight seconds; past that the line is dead.
        longest = min(self.timeout_s, self.HELD_S) if do == "wait" else self.timeout_s
        try:
            if self._open is None:
                return json.loads(self._kept(self.url, body, headers, longest))
            request = urllib.request.Request(self.url, body, headers)
            with self._open(request, timeout=self.timeout_s) as reply:
                return json.loads(reply.read())
        except urllib.error.HTTPError as exc:
            raise SyncError(f"the line refused {do}: {exc.code}") from exc
        except (OSError, ValueError) as exc:
            raise SyncRemoteUnreachable(f"the line can't be reached: {type(exc).__name__}") from exc

    def list(self, prefix: str) -> list[str]:
        return sorted(self._ask("list", prefix=prefix)["names"])

    def wait(self, mark: str) -> str | None:
        """Returns as soon as there is something new, or after a few seconds; None if the service can't."""
        try:
            return str(self._ask("wait", mark=mark)["mark"])
        except SyncRemoteUnreachable:
            raise
        except SyncError as exc:
            if str(exc).endswith(": 400"):      # an older service
                return None
            raise

    def get(self, prefix: str, name: str) -> bytes:
        return base64.b64decode(self._ask("get", prefix=prefix, name=name)["data"])

    def put(self, prefix: str, name: str, data: bytes) -> None:
        self._ask("put", prefix=prefix, name=name, data=base64.b64encode(data).decode())

    def delete(self, prefix: str, name: str) -> bool:
        return self._ask("delete", prefix=prefix, name=name)["deleted"]

    def say(self, text: str, key: str) -> None:
        """A WhatsApp message to the owner, and to nobody else."""
        self._ask("say", text=text, key=key)

    def answer(self, text: str, *, to: str, mid: str, key: str, ids=()) -> bool:
        """To a guest who wrote. `ids`: the messages this answers; none when it is a later word.
        False when the plain line had already gone out."""
        return bool(self._ask("answer", text=text, to=to, id=mid, key=key, ids=list(ids)).get("sent"))

    def describe(self) -> dict:
        return {"backend": self.name, "kind": "worker"}
