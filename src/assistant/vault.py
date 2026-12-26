"""A locked copy of what makes her herself, kept online in case the laptop dies.

It is packed and locked here, with a key made from a password only the owner
knows, and goes to the owner's own Cloudflare storage through the same door the
WhatsApp line uses. What lies there can't be read without the password.

In it: her memory, the chats, lists, what she learned, and the settings.
Never in it: keys and tokens, recordings, voiceprints, old chat exports.
Seven copies are kept, one for each day of the week.
"""
from __future__ import annotations

import contextlib
import hashlib
import io
import json
import os
import sqlite3
import tarfile
import tempfile
import time
from datetime import datetime
from pathlib import Path

PREFIX = "vault"
MAGIC = b"TIEMA-VAULT-1\n"
CHUNK = 130_000                 # the door takes 200 KB at a time, in base64
MOST = 60_000_000
EVERY_S = 20 * 3600
DAYS = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")
FILES = ("learned.json", "lessons.jsonl", "lists.json", "phone_pairs.json", "scores.jsonl", "whatsapp-line/guests.json", "whatsapp-line/public.md", "persona/humour.toml")
DATABASES = ("assistant.db",)


class VaultError(RuntimeError):
    """Said to the owner as it is."""


def _key(password: str, salt: bytes) -> bytes:
    return hashlib.scrypt(password.encode(), salt=salt, n=2**15, r=8, p=1, maxmem=128 * 1024 * 1024, dklen=32)


def _write_private(path: Path, data: bytes) -> None:
    fresh = path.with_name(path.name + ".new")
    with contextlib.suppress(FileNotFoundError):
        fresh.unlink()
    with os.fdopen(os.open(fresh, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "wb") as out:
        out.write(data)
    fresh.replace(path)


def set_password(key_file: Path, password: str) -> None:
    """The laptop keeps the key, not the password, so it can lock a copy each day by itself."""
    if len(password) < 10:
        raise VaultError("Make it at least 10 characters. A short sentence is good.")
    salt = os.urandom(16)
    _write_private(key_file, json.dumps({"salt": salt.hex(), "key": _key(password, salt).hex()}).encode())


def _kept(key_file: Path) -> tuple[bytes, bytes]:
    try:
        held = json.loads(key_file.read_text())
        return bytes.fromhex(held["salt"]), bytes.fromhex(held["key"])
    except (OSError, ValueError, KeyError) as exc:
        raise VaultError("There's no backup password yet. Run: assist vault setup") from exc


def pack(data_dir: Path, config_path: Path) -> bytes:
    """Everything worth keeping, as one archive in memory. Databases are copied whole while in use."""
    out = io.BytesIO()
    with tarfile.open(fileobj=out, mode="w:gz") as tar, tempfile.TemporaryDirectory(dir=data_dir) as scratch:
        for name in DATABASES:
            if (data_dir / name).is_file():
                copy = Path(scratch) / name
                with contextlib.closing(sqlite3.connect(f"file:{data_dir / name}?mode=ro", uri=True)) as live, contextlib.closing(sqlite3.connect(copy)) as still:
                    live.backup(still)
                tar.add(copy, arcname=name)
        for name in FILES:
            path = data_dir / name
            if path.is_file() and not path.is_symlink():
                tar.add(path, arcname=name)
        if config_path.is_file():
            tar.add(config_path.resolve(), arcname="config.toml")
    if out.tell() > MOST:
        raise VaultError("Her memory has grown too big for this backup.")
    return out.getvalue()


def lock(data: bytes, salt: bytes, key: bytes) -> bytes:
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM

    nonce, head = os.urandom(12), MAGIC + salt
    return head + nonce + AESGCM(key).encrypt(nonce, data, head)


def unlock(blob: bytes, password: str) -> bytes:
    from cryptography.exceptions import InvalidTag
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM

    at = len(MAGIC)
    if not blob.startswith(MAGIC) or len(blob) < at + 28:
        raise VaultError("That isn't one of Tiema's backups.")
    salt, nonce = blob[at:at + 16], blob[at + 16:at + 28]
    try:
        return AESGCM(_key(password, salt)).decrypt(nonce, blob[at + 28:], blob[:at + 16])
    except InvalidTag:
        raise VaultError("Wrong password, or the backup is damaged.") from None


def send(door, blob: bytes, now: datetime | None = None) -> dict:
    """The day's copy. Its list of parts goes last, and is only written once every part reads back right."""
    now = now or datetime.now()
    day, parts = DAYS[now.weekday()], [blob[i:i + CHUNK] for i in range(0, len(blob), CHUNK)]
    for n, part in enumerate(parts):
        door.put(PREFIX, f"{day}.{n:03}.json", part)
    sheet = {"made": now.timestamp(), "parts": len(parts), "size": len(blob), "sha256": hashlib.sha256(blob).hexdigest()}
    if hashlib.sha256(b"".join(door.get(PREFIX, f"{day}.{n:03}.json") for n in range(len(parts)))).hexdigest() != sheet["sha256"]:
        raise VaultError("What arrived online isn't what I sent, so today's backup doesn't count.")
    door.put(PREFIX, f"{day}.sheet.json", json.dumps(sheet).encode())
    return sheet


def copies(door) -> list[tuple[str, dict]]:
    """(day, sheet), newest first."""
    found = []
    for name in door.list(PREFIX):
        if name.endswith(".sheet.json"):
            with contextlib.suppress(ValueError, KeyError, TypeError):
                sheet = json.loads(door.get(PREFIX, name))
                found.append((name.split(".")[0], {"made": float(sheet["made"]), "parts": int(sheet["parts"]), "size": int(sheet["size"]), "sha256": str(sheet["sha256"])}))
    return sorted(found, key=lambda one: -one[1]["made"])


def fetch(door) -> tuple[bytes, dict]:
    """The newest whole copy; a day being overwritten when the laptop died is passed over."""
    for day, sheet in copies(door):
        with contextlib.suppress(Exception):
            blob = b"".join(door.get(PREFIX, f"{day}.{n:03}.json") for n in range(sheet["parts"]))
            if hashlib.sha256(blob).hexdigest() == sheet["sha256"]:
                return blob, sheet
    raise VaultError("I found no whole backup online.")


def restore(blob: bytes, password: str, into: Path) -> list[str]:
    """Into a new folder of its own, never over what is there."""
    data = unlock(blob, password)
    into.mkdir(mode=0o700, parents=True)
    with tarfile.open(fileobj=io.BytesIO(data), mode="r:gz") as tar:
        tar.extractall(into, filter="data")
    return sorted(str(p.relative_to(into)) for p in into.rglob("*") if p.is_file())


class FolderDoor:
    """Backup files downloaded from Cloudflare by hand, when the old laptop and its keys are gone."""

    def __init__(self, folder: Path):
        self.folder = folder

    def list(self, prefix: str) -> list[str]:
        return sorted(p.name for p in self.folder.iterdir() if p.is_file())

    def get(self, prefix: str, name: str) -> bytes:
        return (self.folder / Path(name).name).read_bytes()


def back_up(data_dir: Path, config_path: Path, key_file: Path, door) -> dict:
    salt, key = _kept(key_file)
    return send(door, lock(pack(data_dir, config_path), salt, key))


def due(key_file: Path, last: str | None, now: float) -> bool:
    try:
        return key_file.is_file() and now - float(last or 0) > EVERY_S
    except ValueError:
        return True


def by_hand(do: str, *, data_dir: Path, config_path: Path, key_file: Path, door, folder: str | None = None, ask=None, home: Path | None = None) -> int:
    if ask is None:
        from getpass import getpass as ask
    try:
        if do == "setup":
            print("Choose a backup password. Nobody can recover it, me included: write it down somewhere that isn't this laptop.")
            first = ask("Backup password (it stays hidden): ")
            if first != ask("The same again: "):
                raise VaultError("Those two were different. Nothing changed.")
            set_password(key_file, first)
            do = "now"
        if do == "now":
            sheet = back_up(data_dir, config_path, key_file, door())
            print(f"Backed up, locked and checked: {sheet['size'] / 1e6:.1f} MB. I'll do it once a day from now on.")
        elif do == "status":
            _kept(key_file)
            rows = copies(door())
            print("\n".join(f"{day}: {datetime.fromtimestamp(s['made']):%-d %B %H:%M}, {s['size'] / 1e6:.1f} MB" for day, s in rows) or "No backup online yet.")
        else:
            blob, sheet = fetch(FolderDoor(Path(folder).expanduser()) if folder else door())
            into = (home or Path.home()) / f"Tiema restored {time.strftime('%Y-%m-%d %H%M%S')}"
            names = restore(blob, ask("Backup password (it stays hidden): "), into)
            print(f"The backup of {datetime.fromtimestamp(sheet['made']):%-d %B %H:%M} is in {into}: {', '.join(names)}. I changed nothing else.")
    except (EOFError, KeyboardInterrupt):
        print("\nNothing changed.")
        return 1
    except Exception as exc:
        print(exc if isinstance(exc, VaultError) else f"That didn't work: {type(exc).__name__}. Try again in a minute.")
        return 1
    return 0
