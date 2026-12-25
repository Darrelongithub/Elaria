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
