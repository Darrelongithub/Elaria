"""Her own browser: what is free, what needs a yes, what is refused, and the real thing."""
import asyncio
import http.server
import threading

import pytest

from assistant import browser
from assistant.browser import Browser, Refused, press_needs, site, type_needs


def thing(name, kind="button", **more):
    return {"name": name, "kind": kind, "href": "", "form": False, "search": False, "secret": False, **more}


@pytest.mark.parametrize("url", [
    "file:///etc/passwd", "javascript:alert(1)", "http://localhost:8080", "http://127.0.0.1/", "https://192.168.1.1",
    "https://router.local", "https://intranet", "https://user:pw@a.com", "https://a.com:8443", "https://mail.google.com/x",
    "https://accounts.google.com", "https://www.paypal.com", "https://ke.equitybankgroup.com", "https://web.whatsapp.com", "https://[::1]/"])
def test_places_a_job_may_not_go(url):
    with pytest.raises(Refused):
        site(url)


def test_places_it_may():
    assert site("https://www.youtube.com/results?search_query=a") == "www.youtube.com"


def test_what_a_press_needs():
    assert press_needs(thing("Lake Turkana documentary", "link", href="https://youtube.com/watch?v=1")) == ""
    assert press_needs(thing("Skip ad")) == press_needs(thing("Reject all", form=True)) == ""
    for item in (thing("Place order"), thing("Continue"), thing("Next", form=True), thing("Subscribe"), thing("Accept all"),
                 thing("Delete account", "link", href="https://a.com/x"), thing("x", "link", href="javascript:go()"),
                 thing("Get it", "link", href="https://a.com/x", download=True)):
        assert press_needs(item) == "ask", item
    for item in (thing("Sign in"), thing("Log in", "link", href="https://a.com"), thing("I'm not a robot"), thing("x", secret=True)):
        assert press_needs(item) == "never", item


def test_what_typing_needs():
    box = thing("Search", "box", search=True)
    assert type_needs(box, "shop.example", private=False) == "" and type_needs(box, "shop.example", private=True) == "ask"
    assert type_needs(box, "www.youtube.com", private=True) == ""
    assert type_needs(thing("Comment", "box"), "a.com", private=False) == "ask"
    assert type_needs(thing("Password", "box", secret=True, search=True), "a.com", private=False) == "never"


PAGE = b"""<html><title>Shop</title><body><h1>Tea shop</h1><a href="/two" target="_blank">Second page</a>
<form action="/found"><input type="search" name="q" placeholder="Search tea"></form>
<form method="post" action="/order"><input name="note" placeholder="Note"><input type="password" name="p" placeholder="Secret">
<button>Place order</button></form><a href="http://inside.lan/">Router</a>
<div style="position:relative"><button id="b">More</button><div style="position:absolute;inset:0">cover</div></div>
<script>window.eyes={look(){return {}}}</script></body></html>"""


@pytest.fixture
def shop(tmp_path, monkeypatch):
    if Browser.program() is None:
        pytest.skip("no Chrome here")
    asked = []

    class Shop(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            asked.append(("GET", self.path))
            self.send_response(200)
            self.send_header("Content-Type", "text/html")
            self.end_headers()
            self.wfile.write(PAGE if self.path == "/" else f"<title>{self.path}</title><p>here</p>".encode())

        def do_POST(self):
            asked.append(("POST", self.path))
            self.do_GET()

        def log_message(self, *a):
            pass

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Shop)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    home, real = f"http://127.0.0.1:{server.server_port}", browser.site
    monkeypatch.setattr(browser, "site", lambda url: "shop.example" if url.startswith(home) else real(url))
    b = Browser(tmp_path / "profile", headless=True, resolve=lambda host: [])
    b.home, b.asked = home, asked
    yield b
    if b.running:
        b._process._transport.close()
    server.shutdown()


async def test_the_real_browser(shop):
    questions = []

    async def no(question):
        questions.append(question)
        return False

    async def yes(question):
        questions.append(question)
        return True

    def number(name):
        return next(i for i, item in enumerate(shop._items) if item["name"] == name)

    seen = await shop.go(shop.home + "/")
    assert "Tea shop" in seen and "button: Place order" in seen
    with pytest.raises(Refused, match="didn't say yes"):
        await shop.press(number("Place order"), no)
    assert questions == ['I\'m on shop.example. Can I press "Place order"?'] and ("POST", "/order") not in shop.asked
    with pytest.raises(Refused, match="user alone"):
        await shop.type(number("Secret"), "hunter2", yes, private=False)
    with pytest.raises(Refused, match="covering"):
        await shop.press(number("More"), no)
    with pytest.raises(Refused, match="inside this network"):
        await shop.press(number("Router"), yes)
    await shop.go(shop.home + "/")
    await shop.type(number("Search tea"), "green tea", no, private=False)
    assert ("GET", "/found?q=green+tea") in shop.asked and len(questions) == 2       # the order and the router
    await shop.go(shop.home + "/")
    assert "/two" in await shop.press(number("Second page"), no)
    await shop.go(shop.home + "/")
    await shop.press(number("Place order"), yes)
    assert ("POST", "/order") in shop.asked
    await shop.close()
    assert not shop.running
    with pytest.raises(Refused):
        await shop.look()


def test_signing_in_by_hand_is_not_driven(tmp_path, monkeypatch):
    ran = []
    monkeypatch.setattr(Browser, "program", staticmethod(lambda: "chrome"))
    monkeypatch.setattr(browser.subprocess, "run", lambda a, **k: ran.append(a) or browser.subprocess.CompletedProcess(a, 0))
    assert browser.by_hand(tmp_path / "p") == 0
    assert not any("remote-debugging" in a for a in ran[0])
    (tmp_path / "p" / "SingletonLock").symlink_to("gone")
    assert browser.by_hand(tmp_path / "p") == 1 and len(ran) == 1


async def test_how_chrome_is_started(tmp_path, monkeypatch):
    """High pipe numbers (Chrome wants 3 and 4 itself), Wayland, and none of her keys."""
    ran = {}

    async def look(*args, **more):
        ran.update(more, args=args)
        raise OSError("far enough")

    monkeypatch.setattr(browser.asyncio, "create_subprocess_exec", look)
    monkeypatch.setattr(Browser, "program", staticmethod(lambda: "chrome"))
    monkeypatch.setenv("WAYLAND_DISPLAY", "wayland-1")
    monkeypatch.setenv("SOME_API_KEY", "x")
    with pytest.raises(OSError):
        await Browser(tmp_path / "p").start()
    assert min(ran["pass_fds"]) >= 64 and "--ozone-platform=wayland" in ran["args"]
    assert "SOME_API_KEY" not in ran["env"] and "WAYLAND_DISPLAY" in ran["env"]


async def test_a_closed_window_is_an_error_not_a_hang(shop):
    await shop.go(shop.home + "/")
    shop._process.terminate()
    await asyncio.wait_for(shop._process.wait(), 10)
    with pytest.raises(Refused):
        await shop.look()
    await shop.close()
