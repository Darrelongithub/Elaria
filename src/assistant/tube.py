"""Playing something on YouTube without asking a model anything.

"Play me something" means the first good thing on the owner's own front page;
"play lofi beats on YouTube" means the first real result. Choosing among those
took a model over half a minute and it chose no better.
"""

from __future__ import annotations

import asyncio
import json
import random
import re
import time
from urllib.parse import quote_plus

from .browser import Refused

_I = re.IGNORECASE
_ASK = re.compile(
    r"^\s*(?:(?:hey|ok|okay|(?:tiema|elaria)|please|so|now|can you|could you|i want you to)[\s,.]+)*(?:open\s+(?:up\s+)?(?P<at>you\s?tube)\s+(?:and|then)\s+)?"
    r"(?:play|put\s+on)\s+(?:for\s+)?(?:me\s+)?(?P<what>.+?)(?P<on>\s+(?:on|from|in)\s+(?:my\s+)?you\s?tube)?(?:\s+(?:please|for me|now))*[\s.!?]*$", _I)
_ANYTHING = re.compile(r"^(?:something|anything|whatever|some|a|any)?\s*(?:really\s+)?(?:good|nice|random|cool|interesting|fun|new|else|i(?:'d| would| might)? like)?\s*(?:video|videos|to watch)?$", _I)
#: These want a look at more than a page of results.
_THINK = re.compile(r"\b(?:history|liked|subscriptions?|playlist|watch later|then|and\s+(?:then|make|write|tell|open|find)|latest|newest|spotify|vlc|it|that|this|next|last|previous)\b", _I)

_CHOICES = """(() => {
  const out = [], seen = new Set();
  for (const a of document.querySelectorAll('a[href*="/watch?v="]')) {
    const box = a.closest('ytd-rich-item-renderer,ytd-video-renderer,yt-lockup-view-model,ytd-grid-video-renderer'), id = new URL(a.href).searchParams.get('v');
    const r = a.getBoundingClientRect();
    if (!box || seen.has(id) || r.width < 4 || r.height < 4) continue;
    const says = box.innerText || '', head = box.querySelector('#video-title,h3');
    const name = ((head && (head.innerText || head.title)) || '').replace(/\\s+/g, ' ').trim();
    if (!name) continue;
    seen.add(id);
    if (/[?&]list=/.test(a.href) || /\\b(LIVE|Sponsored|Premieres|UPCOMING)\\b/.test(says) || box.querySelector('ytd-ad-slot-renderer,ytd-in-feed-ad-layout-renderer')) continue;
    out.push({id, name: name.slice(0, 120), seen: !!box.querySelector('ytd-thumbnail-overlay-resume-playback-renderer,yt-thumbnail-overlay-progress-bar-view-model')});
    if (out.length >= 14) break;
  }
  return JSON.stringify(out);
})()"""
_START = """(() => {
  const v = document.querySelector('video.html5-main-video,video');
  if (!v || !location.pathname.startsWith('/watch')) return 'wait';
  if (!v.paused && v.readyState > 2) return 'playing';
  v.play().catch(() => {});
  return 'wait';
})()"""


def wanted(text: str) -> str | None:
    """What to look for, "" for anything at all, None if this isn't for here."""
    m = _ASK.match(" ".join(text.replace("’", "'").split()))
    if m is None or _THINK.search(m["what"]):
        return None
    what = re.sub(r"^(?:some|a|an|the)\s+", "", m["what"].strip(), flags=_I)
    if _ANYTHING.match(m["what"].strip()) and re.search(r"thing|whatever|video|watch", m["what"], _I):
        return ""
    if topic := re.match(r"(?:something|anything)\s+(?:(?:about|on|with)\s+)?(.+)", m["what"].strip(), _I):
        return topic[1]
    return what if m["at"] or m["on"] or re.search(r"\b(?:video|documentary|podcast|movie trailer)s?\b", what, _I) else None


async def _value(browser, code: str):
    made = await browser._ask("Runtime.evaluate", expression=code, returnByValue=True, userGesture=True)
    return (made.get("result") or {}).get("value")


async def _until(browser, code: str, enough, within: float):
    ends, got = time.monotonic() + within, None
    while time.monotonic() < ends:
        try:
            got = await _value(browser, code)
            if enough(got):
                return got
        except Refused:
            if not browser.running:
                raise
        await asyncio.sleep(0.2)
    return got


async def play(browser, what: str) -> str:
    """The name of what is now playing. Raises Refused."""
    async with browser.lock:
        browser.taken = False
        await browser.start()
        try:
            page = "https://www.youtube.com/" + (f"results?search_query={quote_plus(what)}" if what else "")
            await browser._allowed(page)
            await browser._ask("Page.navigate", url=page, within=20)
            choices = json.loads(await _until(browser, _CHOICES, lambda got: len(json.loads(got or "[]")) >= (3 if what else 6), 12) or "[]")
            if not choices:
                raise Refused("YouTube showed nothing to play")
            fresh = [c for c in choices if not c["seen"]] or choices
            pick = fresh[0] if what else random.choice(fresh[:6])
            await browser._ask("Page.navigate", url=f"https://www.youtube.com/watch?v={quote_plus(pick['id'])}", within=20)
            if await _until(browser, _START, lambda got: got == "playing", 12) != "playing":
                raise Refused(f"{pick['name']} is open, but it hasn't started. Press play")
        except Refused:
            await browser.leave()
            raise
        await browser.leave()               # the tab is the owner's now
    return pick["name"]
