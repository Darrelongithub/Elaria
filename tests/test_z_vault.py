"""Her locked backup: whole, unreadable without the password, and never over what is there."""
import json
import sqlite3
from datetime import datetime

import pytest

from assistant import vault

PASSWORD = "a made up sentence"


class Door:
    def __init__(self):
        self.held = {}

    def put(self, prefix, name, data):
        assert prefix == "vault" and name.endswith(".json") and len(data) <= vault.CHUNK
        self.held[name] = data

    def get(self, prefix, name):
        return self.held[name]

    def list(self, prefix):
        return sorted(self.held)


@pytest.fixture
def home(tmp_path):
    data = tmp_path / "data"
    (data / "whatsapp-line").mkdir(parents=True)
    (data / "audio").mkdir()
    db = sqlite3.connect(data / "assistant.db")
    db.execute("create table facts(text)")
    db.executemany("insert into facts values(?)", [(f"likes tea {n} " + str(hash(n * 7919)),) for n in range(20000)])
    db.commit()                                         # left open: she is running while it is copied
    (data / "whatsapp-line" / "guests.json").write_text('{"a": "saturday at java"}')
    (data / "audio" / "me.wav").write_text("VOICE")
    (tmp_path / "config.toml").write_text("[privacy]\n")
    (tmp_path / "whatsapp.env").write_text("ALIVE_MAC_KEY=SECRETKEY")
    vault.set_password(tmp_path / "vault.key", PASSWORD)
    yield tmp_path
    db.close()


def made(home, door):
    return vault.back_up(home / "data", home / "config.toml", home / "vault.key", door)


def test_it_comes_back_whole_and_only_with_the_password(home):
    door = Door()
    sheet = made(home, door)
    online = b"".join(door.held.values())
    assert sheet["parts"] > 1 and b"java" not in online and b"SQLite" not in online
    blob, _ = vault.fetch(door)
    with pytest.raises(vault.VaultError, match="Wrong password"):
        vault.restore(blob, "not the password", home / "no")
    assert not (home / "no").exists()
    names = vault.restore(blob, PASSWORD, home / "back")
    assert names == ["assistant.db", "config.toml", "whatsapp-line/guests.json"]        # no key, no voice
    assert sqlite3.connect(home / "back" / "assistant.db").execute("select count(*) from facts").fetchone() == (20000,)
    with pytest.raises(FileExistsError):
        vault.restore(blob, PASSWORD, home / "back")


def test_a_half_written_day_falls_back_to_the_day_before(home):
    door, salt_key = Door(), vault._kept(home / "vault.key")
    vault.send(door, vault.lock(b"friday", *salt_key), datetime(2026, 12, 25, 3))
    vault.send(door, vault.lock(b"saturday", *salt_key), datetime(2026, 12, 26, 3))
    door.held["sat.000.json"] = b"cut short"
    assert vault.unlock(vault.fetch(door)[0], PASSWORD) == b"friday"


def test_a_bad_arrival_is_not_called_a_backup(home):
    class Lossy(Door):
        def get(self, prefix, name):
            return b"x"
    door = Lossy()
    with pytest.raises(vault.VaultError, match="doesn't count"):
        made(home, door)
    assert not any("sheet" in n for n in door.held)


def test_by_hand_from_password_to_downloaded_files(home, capsys):
    door, said = Door(), iter(["short", "short", PASSWORD, "different", PASSWORD, PASSWORD, PASSWORD])
    run = lambda do, **k: vault.by_hand(do, data_dir=home / "data", config_path=home / "config.toml", key_file=home / "new.key", door=lambda: door, ask=lambda _: next(said), home=home, **k)  # noqa: E731
    assert run("status") == 1 and run("setup") == 1 and run("setup") == 1 and not (home / "new.key").exists()
    assert run("setup") == 0 and (home / "new.key").stat().st_mode & 0o777 == 0o600 and PASSWORD not in (home / "new.key").read_text()
    assert run("status") == 0
    folder = home / "downloaded"
    folder.mkdir()
    for name, data in door.held.items():
        (folder / name).write_bytes(data)
    assert run("restore", folder=str(folder)) == 0 and "I changed nothing else" in capsys.readouterr().out


def test_once_a_day_and_only_with_a_password(home):
    assert vault.due(home / "vault.key", None, 1e9) and not vault.due(home / "vault.key", str(1e9 - 3600), 1e9)
    assert not vault.due(home / "missing.key", None, 1e9)


async def test_the_service_keeps_it_and_never_deletes_it():
    import time
    from types import SimpleNamespace

    from alive.cf_link import HEADER, handle, signature
    from alive.cf_r2 import InMemoryR2Bucket, R2SyncBackend

    async def kv_set(*a):
        pass
    deps = SimpleNamespace(config=SimpleNamespace(mac_key="k" * 32), store=SimpleNamespace(kv_set=kv_set), backend=R2SyncBackend(InMemoryR2Bucket()))

    async def ask(do, **more):
        body = json.dumps({"do": do, "at": time.time(), "prefix": "vault", **more}).encode()
        return await handle("POST", {HEADER: signature(body, "k" * 32)}, body, deps=deps)
    import base64
    for text in (b"one", b"two"):                       # next week's copy replaces this week's
        assert (await ask("put", name="sat.000.json", data=base64.b64encode(text).decode()))[0] == 200
    assert base64.b64decode(json.loads((await ask("get", name="sat.000.json"))[1])["data"]) == b"two"
    assert json.loads((await ask("list"))[1])["names"] == ["sat.000.json"]
    assert (await ask("delete", name="sat.000.json"))[0] == 400
    big = base64.b64encode(b"x" * vault.CHUNK).decode()
    assert (await ask("put", name="sat.001.json", data=big))[0] == 200
