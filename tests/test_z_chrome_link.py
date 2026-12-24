"""Working in the user's own Chrome: a real Chrome, the real extension, a pretend shop."""
import asyncio
import base64
import hashlib
import json
from pathlib import Path

import pytest
from test_z_browser import shop  # noqa: F401  (the pretend shop, with its own browser)

from assistant import chrome_link
from assistant.browser import Browser, Refused
from assistant.chrome_link import EXTENSION_ID, SignedInBrowser

EXTENSION = Path(__file__).resolve().parents[1] / "browser/elaria-chrome"


def test_the_extension_is_the_one_chrome_will_let_in(tmp_path):
    made = json.loads((EXTENSION / "manifest.json").read_text())
    digest = hashlib.sha256(base64.b64decode(made["key"])).hexdigest()[:32]
    assert "".join(chr(97 + int(c, 16)) for c in digest) == EXTENSION_ID
    assert made["permissions"] == ["debugger", "nativeMessaging", "alarms"]
    folder = chrome_link.install(tmp_path / "line", home=tmp_path)
    host = json.loads((folder / f"{chrome_link.NAME}.json").read_text())
    assert host["allowed_origins"] == [f"chrome-extension://{EXTENSION_ID}/"]


async def test_without_chrome_it_says_so(tmp_path):
    b = SignedInBrowser(tmp_path / "line")
    await b.listen()
    assert (tmp_path / "line").stat().st_mode & 0o777 == 0o600
    with pytest.raises(Refused, match="isn't open"):
        await b.go("https://www.youtube.com/")
    await b.stop()


async def test_the_real_chrome(shop, tmp_path):  # noqa: F811
    line = tmp_path / "line"
    chrome_link.install(line, folder=shop.profile / "NativeMessagingHosts")
    hers = SignedInBrowser(line, resolve=lambda host: [])
    await hers.listen()
    args = Browser.start.__globals__["asyncio"].create_subprocess_exec

    async def with_extensions(*given, **more):
        given = [g for g in given if g != "--disable-extensions"]
        return await args(*given[:-1], "--enable-unsafe-extension-debugging", given[-1], **more)

    Browser.start.__globals__["asyncio"].create_subprocess_exec = with_extensions
    try:
        await shop.start()                      # stands in for the user's running Chrome
    finally:
        Browser.start.__globals__["asyncio"].create_subprocess_exec = args

    async def tabs():
        shop._session, kept = "", shop._session
        try:
            return [t["url"] for t in (await shop._ask("Target.getTargets"))["targetInfos"] if t["type"] == "page"]
        finally:
            shop._session = kept

    kept, shop._session = shop._session, ""
    assert (await shop._ask("Extensions.loadUnpacked", path=str(EXTENSION)))["id"] == EXTENSION_ID
    shop._session = kept
    for _ in range(100):
        if hers.connected:
            break
        await asyncio.sleep(0.1)
    assert hers.connected

    async def no(question):
        return False

    def number(name):
        return next(i for i, item in enumerate(hers._items) if item["name"] == name)

    assert "Tea shop" in await hers.go(shop.home + "/")
    with pytest.raises(Refused, match="didn't say yes"):
        await hers.press(number("Place order"), no)
    await hers.type(number("Search tea"), "green", no, private=False)
    assert ("GET", "/found?q=green") in shop.asked
    with pytest.raises(Refused, match="inside this network"):
        await hers.go("http://192.168.1.1/")
    with pytest.raises(Refused, match="not allowed"):
        await hers._ask("Network.getAllCookies")
    before = await tabs()
    await hers.leave()
    assert await tabs() == before and not hers.running          # left open for the user
    await hers.go(shop.home + "/two")
    assert len(await tabs()) == len(before) + 1
    await hers.close()
    assert await tabs() == before
    await shop.close()
    for _ in range(50):
        if not hers.connected:
            break
        await asyncio.sleep(0.1)
    assert not hers.connected
    await hers.stop()
