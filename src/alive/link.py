"""The laptop's side of `cf_link`: the sync backend `alive_sync` already expects,
speaking to the Worker directly, so no storage account or extra tool is needed."""

from __future__ import annotations

import base64
import json
import re
import time
import urllib.error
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


class LinkBackend:
    name, is_fixture = "worker", False

    def __init__(self, url: str, mac_key: str, *, opener=urllib.request.urlopen, timeout_s: float = 20):
        if not url.startswith("https://") or len(mac_key) < 16:
            raise SyncError("the WhatsApp line needs its https address and key")
        self.url, self._key, self._open, self.timeout_s = url.rstrip("/") + PATH, mac_key, opener, timeout_s

    def _ask(self, do: str, **more) -> dict:
        body = json.dumps({"do": do, "at": time.time(), **more}).encode()
        request = urllib.request.Request(self.url, body, {
            HEADER: signature(body, self._key), "Content-Type": "application/json", "User-Agent": "Elaria"})
        try:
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
