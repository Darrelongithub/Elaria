"""Reading unread mail: only the named accounts, nothing private, nothing but reading."""
import asyncio
import base64
import contextlib
import hashlib
import json
import re
from pathlib import Path

import pytest

from assistant import mailbox
from assistant.mailbox import Mailbox, read_feed

EXTENSION = Path(__file__).resolve().parents[1] / "browser/elaria-mail"


def feed(whose, *letters):
    rows = "".join(f'<entry><title>{s}</title><summary>{p}</summary><link rel="alternate" href="http://mail.google.com/mail/u/0?message_id=19ab{i}&amp;view=conv"/>'
                   f"<issued>2026-12-25T08:00:00Z</issued><author><name>{n}</name><email>x@school.example</email></author></entry>"
                   for i, (n, s, p) in enumerate(letters))
    return f'<?xml version="1.0"?><feed version="0.3" xmlns="http://purl.org/atom/ns#"><title>Gmail - Inbox for {whose}</title><fullcount>{len(letters)}</fullcount>{rows}</feed>'


SCHOOL = feed("me@school.example", ("Office", "Sports day moved to Friday", "Bring a hat"), ("Bank", "Your statement", "..."),
              ("App", "Your login code", "123456"), ("Nurse", "About your doctor visit", ""))
SPARE = feed("spare@gmail.com", ("Shop", "Sale", "Big"))


async def profile(line, feeds, asked):
    reader, writer = await asyncio.open_unix_connection(str(line), limit=2**24)
    while row := await reader.readline():
        m = json.loads(row)
        asked.append(m["path"])
        n = int(re.search(r"/u/(\d)/", m["path"])[1])
        text = feeds[n] if n < len(feeds) else feeds[0]
        if m["path"].endswith(f"/{n}/"):
            text = 'GLOBALS=[1,2,3,4,5,6,7,8,9,"ab12cd34ef",1]'
        elif "view=pt" in m["path"]:
            text = "<title>x</title><style>p{}</style><p>Meet at <b>8:30</b></p><p>Your doctor wrote</p><div>Password: hunter2</div>"
        writer.write(json.dumps({"id": m["id"], "result": {"status": 200, "text": text}}).encode() + b"\n")


@contextlib.asynccontextmanager
async def two(tmp_path):
    box, asked = Mailbox(tmp_path / "m.sock", ["Me@school.example", "gone@gmail.com"], personal=lambda t: "doctor" in t), []
    await box.listen()
    going = [asyncio.create_task(profile(box.line, f, asked)) for f in ([SPARE], [SCHOOL])]
    while box.profiles < 2:
        await asyncio.sleep(0.01)
    yield box, asked
    await box.stop()
    await asyncio.gather(*going, return_exceptions=True)


async def test_both_profiles_are_read_and_only_named_accounts_come_back(tmp_path):
    async with two(tmp_path) as (box, asked):
        letters, held, missing = await box.unread()
        seen, private = await box.accounts(), box.line.stat().st_mode & 0o077 == 0
    assert [(one.subject, one.number) for one in letters] == [("Sports day moved to Friday", "19ab0")]
    assert held == 3 and missing == ["gone@gmail.com"]
    assert seen == ["me@school.example", "spare@gmail.com"]
    assert all(path.endswith("/feed/atom") for path in asked) and private


async def test_a_whole_mail_loses_only_its_private_lines(tmp_path):
    async with two(tmp_path) as (box, asked):
        letters, held, _missing = await box.unread(whole=True)
        assert [one.body for one in letters] == ["Meet at 8:30"] and held == 3
        assert "8:30" in mailbox.ask_about(letters, today="Friday", owner="Sam")
        assert asked[-1].endswith(f"permmsgid=msg-f:{int('19ab0', 16)}")


async def test_a_sleeping_profile_is_woken_once(tmp_path):
    woken = []
    box = Mailbox(tmp_path / "m", ["me@school.example"], wake=lambda: woken.append(1) or False)
    assert (await box.unread())[2] == ["me@school.example"] and woken == [1]


async def test_no_chrome_is_said_not_guessed(tmp_path):
    assert await Mailbox(tmp_path / "m", ["me@school.example"]).unread() == ([], 0, ["me@school.example"])


@pytest.mark.parametrize("text", ["", "<html>Sign in</html>", "<feed/>", '<!DOCTYPE x [<!ENTITY a "b">]><feed>&a;</feed>'])
def test_a_page_that_is_not_the_feed_is_nothing(text):
    assert read_feed(text) is None


def test_the_extension_can_only_read_gmail():
    made = json.loads((EXTENSION / "manifest.json").read_text())
    assert made["permissions"] == ["nativeMessaging", "alarms"] and made["host_permissions"] == ["https://mail.google.com/*"]
    digest = hashlib.sha256(base64.b64decode(made["key"])).hexdigest()[:32]
    assert "".join(chr(97 + int(c, 16)) for c in digest) == mailbox.EXTENSION_ID
    code = (EXTENSION / "worker.js").read_text()
    assert code.count("fetch(") == 1 and "method: 'GET'" in code
    may = re.compile(re.search(r"MAY = /(.+)/;", code)[1].replace(r"\/", "/"))
    assert may.match("/mail/u/1/feed/atom") and may.match("/mail/u/0/") and may.match("/mail/u/0/?ui=2&ik=ab12cd34ef&view=pt&search=all&permmsgid=msg-f:1799999999999999999")
    for bad in ("/mail/u/0/?ui=2&act=tr", "/mail/u/0/?logout", "/mail/u/0/feed/atom?x", "//evil.example/", "/mail/u/0/?ui=2&ik=ab12cd34ef&view=up&act=dl"):
        assert not may.match(bad)


async def test_what_was_last_read_outlives_chrome(tmp_path, monkeypatch):
    async with two(tmp_path) as (box, asked):
        assert [one.body for one in (await box.unread(whole=True, patient=True))[0]] == ["Meet at 8:30"]
        read = len(asked)
        assert (await box.unread(whole=True))[0][0].body == "Meet at 8:30"
        assert all(p.endswith("/feed/atom") for p in asked[read:])         # its body was kept
    for _ in range(100):
        if not box.profiles:
            break
        await asyncio.sleep(0.01)
    letters, held, missing = await box.unread(whole=True)
    assert [one.body for one in letters] == ["Meet at 8:30"] and held == 3 and missing == ["gone@gmail.com"]
    assert list(box.stale) == ["me@school.example"]
    monkeypatch.setattr(mailbox.Mailbox, "KEEP_S", -1.0)
    assert (await box.unread())[2] == ["me@school.example", "gone@gmail.com"] and not box.stale


async def test_a_sleeping_profile_is_not_waited_for_once_its_mail_is_known(tmp_path, monkeypatch):
    monkeypatch.setattr(mailbox.Mailbox, "KNOWN_S", 0.05)
    box = Mailbox(tmp_path / "m", ["me@school.example"], wake=lambda: True)
    box._kept["me@school.example"] = (mailbox.time.time(), (0, []))
    got = await asyncio.wait_for(box.unread(whole=True), 1.0)
    assert got == ([], 0, []) and "me@school.example" in box.stale


def test_chrome_is_never_started_where_it_cannot_find_itself(tmp_path, monkeypatch):
    ran = []
    monkeypatch.setattr(mailbox.shutil, "which", lambda name: "/usr/bin/google-chrome")
    monkeypatch.setattr(mailbox.subprocess, "run", lambda *a, **k: ran.append(a))
    monkeypatch.setattr(mailbox, "profiles_with_it", lambda chrome: ["Profile 1"])
    (tmp_path / "SingletonLock").symlink_to("Laptop-1")
    (tmp_path / "SingletonSocket").symlink_to(tmp_path / "hidden" / "SingletonSocket")
    assert mailbox.wake_profiles(tmp_path) is False and not ran
    (tmp_path / "hidden").mkdir()
    (tmp_path / "hidden" / "SingletonSocket").write_text("")
    assert mailbox.wake_profiles(tmp_path) is True and len(ran) == 1


def test_the_daemon_wakes_no_profiles():
    assert "wake=mailbox.wake_profiles" not in (Path(mailbox.__file__).parent / "daemon.py").read_text()


def test_a_running_chrome_without_its_lock_is_noticed(tmp_path):
    from assistant.desk import chrome_lost
    proc = tmp_path / "proc"
    for pid, line in (("1", b"/opt/google/chrome/chrome --type=renderer"), ("2", b"/opt/google/chrome/chrome\0--user-data-dir=/x"),
                      ("3", b"python3\0/opt/google/chrome/chrome")):
        (proc / pid).mkdir(parents=True)
        (proc / pid / "cmdline").write_bytes(line)
    assert not chrome_lost(tmp_path, proc)              # none of those is the owner's Chrome
    (proc / "4").mkdir()
    (proc / "4" / "cmdline").write_bytes(b"/opt/google/chrome/chrome\0")
    assert chrome_lost(tmp_path, proc)
    (tmp_path / "SingletonLock").symlink_to("laptop-4")
    assert not chrome_lost(tmp_path, proc)


@pytest.mark.parametrize(("argv", "stopped"), [
    (["google-chrome", "https://mail.google.com"], True), (["xdg-open", "https://youtube.com"], True),
    (["gtk-launch", "google-chrome"], True), (["xdg-open", "/home/x/page.html"], True),
    (["xdg-open", "/home/x/cv.pdf"], False), (["gtk-launch", "spotify"], False),
    (["google-chrome", "--user-data-dir=/x", "--app=https://a.b"], False)])
def test_nothing_is_opened_in_a_chrome_that_lost_its_lock(argv, stopped):
    from assistant.desk import CHROME_LOST, Desktop
    ran = []
    desktop = Desktop(run=lambda a, *_, **__: (ran.append(a), (1, ""))[1], app_dirs=[])
    desktop.chrome_lost = lambda: True
    said = desktop.launch(argv)
    assert (said == CHROME_LOST) is stopped and bool(ran) is not stopped
