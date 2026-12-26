"""Find words on the screen and say where they are. Runs on this laptop only.

The accessibility bus knows buttons; it does not know the word "blueprint" in a
paragraph or a terminal. This reads the picture instead, with RapidOCR (Apache-2.0,
github.com/RapidAI/RapidOCR). The picture is held in memory for the one request,
is never written down, and nothing read from it goes to a model.
"""

from __future__ import annotations

import json
import re
import subprocess
import threading
from difflib import SequenceMatcher

_I = re.IGNORECASE
_MARK = r"(?:circle|encircle|highlight|underline|mark|ring|point\s+(?:at|to|out)|put\s+a\s+(?:circle|ring)\s+(?:around|round|on)|draw\s+a\s+(?:circle|ring)\s+(?:around|round|on)|zungushia)"
_FIND = r"(?:find|spot|locate|show|see|read|look\s+for|search\s+for)"
_KIND = r"(?:words?|text|phrase|name|sentence|number|line|heading|title)"
_PLACE = (r"(?:(?:which|that)\s+(?:is|are)\s+)?(?:(?:somewhere|anywhere|right\s+here|here)\s+)?"
          r"(?:on|in|at|from)\s+(?:my|the|this|that)\s+(?:current\s+)?"
          r"(?:screen|page|web\s?page|website|site|tab|window|document|terminal|display|laptop)")
#: What can be said around the words without being any of them.
_FILLER = re.compile(
    rf"\b(?:for\s+me|please|(?:right\s+)?now|real\s+quick|quickly|{_PLACE}|"
    rf"(?:and\s+|then\s+)*(?:{_MARK})\s+(?:it|them|that)(?:\s+for\s+me)?|"
    rf"(?:and\s+|then\s+)*(?:show|tell)\s+me\s+where\s+(?:it|that)(?:\s+is|'s))\b", _I)
_LEAD = re.compile(
    r"^(?:(?:hey|hi|ok|okay|so|just|(?:tiema|elaria)|and|yes|yeah|no|now|then|also|"
    r"i\s+(?:said|meant|want\s+you\s+to|need\s+you\s+to|asked\s+you\s+to|would\s+like\s+you\s+to)|i'd\s+like\s+you\s+to|"
    r"you(?:'re|\s+are)\s+(?:supposed\s+)?to|you\s+(?:need|have)\s+to|(?:can|could|will|would)\s+you|are\s+you\s+able\s+to|"
    r"help\s+me|try\s+(?:to|and)|(?:have\s+a\s+|take\s+a\s+)?(?:look|check|read)(?:\s+(?:at|through))?(?:\s+(?:my|the|this)\s+screen)?\s+and|"
    r"(?:have\s+a\s+|take\s+a\s+)?look\s+(?:at|on)\s+(?:my|the|this)\s+screen)\b[\s,.]*)+", _I)
_ASK = re.compile(rf"^(?:{_MARK}|{_FIND}|where(?:'s|\s+is|\s+are|\s+does\s+it\s+say|\s+it\s+says?)?)\s+(?:me\s+)?", _I)
_BEFORE = re.compile(
    rf"^(?:(?:where|what|which)\s+)?(?:it\s+says?\s+)?(?:(?:the|a|an|that|this|every|all|any)\s+)?(?:(?:of\s+)?(?:the\s+)?{_KIND}\s+)?"
    r"(?:(?:that\s+)?(?:says?|reads?|called|saying)\s+)?", _I)

AGAIN = re.compile(r"^\s*(?:(?:please|ok|okay|yes|no|can\s+you|could\s+you|just|(?:tiema|elaria))[\s,]+)*"
                   r"(?:try|look|check|do\s+(?:it|that)|find\s+it|circle\s+it)(?:\s+(?:it|that))?\s*(?:once\s+more|again|now)"
                   r"(?:[\s,]+(?:please|now|for\s+me))*[\s.!?]*$", _I)


#: "Suckle the word", "Sakal Dwaad", "saklawa the": "circle the word", misheard.
_MISHEARD = re.compile(
    r"^\s*(?:(?:please|(?:tiema|elaria)|elara|hey|ok|okay|can\s+you)[\s,.]+)*"
    r"(?:s[aeiou]+r?[ck]+[aeiou]*l+\w*|circ\w*|cycle|psycho)\s+(?:me\s+)?"
    r"(?:(?:the\s+|a\s+)?(?:word|ward|wad|world|dw\w+|thew\w+)\s+|(?:the|that)\s+)(?=\w)", _I)


def parse(text: str) -> str | None:
    """The words to look for, or None when this is not about words on the screen."""
    raw = " ".join(str(text or "").replace("’", "'").split())
    if not raw or len(raw) > 200:
        return None
    if len(raw.split()) <= 8:
        raw = _MISHEARD.sub("circle the word ", raw)
    mark = re.search(rf"\b{_MARK}\b", raw, _I)
    place = re.search(rf"\b{_PLACE}\b", raw, _I)
    named = re.search(rf"\b(?:the|a|this|that|every)\s+{_KIND}\b|\bit\s+says?\b", raw, _I)
    then_mark = re.search(rf"\b{_MARK}\s+(?:it|them|that)\b", raw, _I)
    ask = _LEAD.sub("", raw)
    ask = " ".join(_FILLER.sub(" ", ask).split())
    ask = _LEAD.sub("", ask).strip(" ,.?!")
    began = _ASK.match(ask)
    if not began:
        return None
    first = re.match(rf"{_MARK}\b", ask, _I)
    explicit = re.match(r"(?:find|spot|look\s+for)\s+(?:me\s+)?(?:the|a)\s+(?:words?|text)\s", ask, _I)
    if not (explicit or then_mark or (mark and first and (named or place)) or (place and named)):
        return None
    rest = ask[began.end():]
    if quoted := re.search(r"[\"“]([^\"”]+)[\"”]", rest):
        rest = quoted[1]
    else:
        rest = _BEFORE.sub("", rest, count=1)
    words = re.sub(r"(?:\s+(?:is|are|it|says?|and|then|written))+$", "", rest.strip(" \"'“”.,?!"), flags=_I)
    words = re.sub(r"(?<=\w)\s+(?:right\s+)?here$", "", words, flags=_I)
    if named and re.fullmatch(r"the|a|it|that|this|me", words, _I):
        return words            # "circle the word it"
    if len(words) > 80 or not re.search(r"\w", words) or re.fullmatch(
            rf"(?:{_KIND}|it|that|this|them|me|the|a)(?:\s+(?:{_KIND}|it|that))*", words, _I):
        return None
    return words


def _flat(text: str) -> str:
    return re.sub(r"[\W_]+", " ", text.casefold()).strip()


def matches(lines: list[tuple[tuple, str]], phrase: str) -> list[tuple]:
    """Boxes (x, y, w, h) of `phrase` in read lines; near misses only if nothing is exact."""
    want = _flat(phrase)
    if not want:
        return []
    exact, near = [], []
    for (x, y, w, h), text in lines:
        words = [(m.start(), m.end(), _flat(m[0])) for m in re.finditer(r"[^\W_]+", text)]
        size = len(want.split())
        for i in range(len(words) - size + 1):
            part = words[i:i + size]
            got = " ".join(p[2] for p in part)
            alike = 1.0 if got == want or got in (want + "s", want + "es") else (
                SequenceMatcher(None, got, want).ratio() if len(want) > 4 else 0)
            if alike < 0.84:
                continue
            per = w / max(1, len(text))
            box = (x + part[0][0] * per - 4, y - 3, (part[-1][1] - part[0][0]) * per + 8, h + 6)
            (exact if alike == 1.0 else near).append(box)
    return exact or near


class Eye:
    """Loaded on first use, let go when idle: the models are not worth holding."""

    IDLE_S = 120

    def __init__(self):
        self._engine, self._lock, self._timer = None, threading.Lock(), None

    def ready(self) -> bool:
        from importlib.util import find_spec

        return find_spec("rapidocr") is not None

    def _drop(self) -> None:
        with self._lock:
            self._engine = None

    def read(self, png: bytes) -> list[tuple[tuple, str]]:
        import cv2
        import numpy as np

        image = cv2.imdecode(np.frombuffer(png, np.uint8), cv2.IMREAD_COLOR)
        if image is None:
            raise ValueError("unreadable picture")
        with self._lock:
            if self._engine is None:
                from rapidocr import ModelType, RapidOCR

                # The tiny pair found the same words as the small one, in 2 s, not 9.
                self._engine = RapidOCR(params={
                    "Det.model_type": ModelType.TINY, "Rec.model_type": ModelType.TINY,
                    "Det.limit_side_len": 1280, "Det.limit_type": "max", "Rec.rec_batch_num": 1,
                    "EngineConfig.onnxruntime.enable_cpu_mem_arena": False,
                    "Global.log_level": "error", "Global.use_cls": False,
                    "Global.max_side_len": 4000, "Global.text_score": 0.4,
                    "EngineConfig.onnxruntime.intra_op_num_threads": 4})
            made = self._engine(image)
            if self._timer:
                self._timer.cancel()
            self._timer = threading.Timer(self.IDLE_S, self._drop)
            self._timer.daemon = True
            self._timer.start()
        rows = []
        for box, text in zip(made.boxes if made.boxes is not None else (), made.txts or ()):
            xs, ys = [float(p[0]) for p in box], [float(p[1]) for p in box]
            rows.append(((min(xs), min(ys), max(xs) - min(xs), max(ys) - min(ys)), str(text)))
        return rows


def picture() -> tuple[str, float, bytes]:
    """(monitor, scale, PNG) of the monitor in use, kept in memory."""
    seen = json.loads(subprocess.run(["hyprctl", "monitors", "-j"], capture_output=True,
                                     timeout=5, check=True).stdout)
    output = next(m for m in seen if m.get("focused"))
    png = subprocess.run(["grim", "-l", "1", "-o", output["name"], "-"], capture_output=True,
                         timeout=10, check=True).stdout
    return output["name"], float(output["scale"]), png


def closest(lines: list[tuple[tuple, str]], phrase: str) -> str:
    """The most similar word read, when it is similar enough to mention."""
    want, best = _flat(phrase), (0.0, "")
    for _, text in lines:
        for word in re.findall(r"[^\W_]{3,}", text):
            best = max(best, (SequenceMatcher(None, _flat(word), want).ratio(), word))
    return best[1] if best[0] >= 0.6 else ""


def circle(phrase: str, eye: Eye, surface, *, look=picture, ttl_ms: int = 12000) -> tuple[bool, str]:
    """Ring the words on the screen. (found, what to say)."""
    if not eye.ready():
        return False, "I can't read words on the screen yet: the text reader isn't installed."
    output, scale, png = look()
    lines = eye.read(png)
    found, shown = matches(lines, phrase), phrase
    if not found:           # "the text blues blueprint": one word of it was a slip
        for word in sorted(set(_flat(phrase).split()), key=len, reverse=True)[:3]:
            if len(word) > 4 and " " in _flat(phrase) and (found := matches(lines, word)):
                shown = word
                break
    if not found:
        if not lines:
            return False, "I looked, but I couldn't read any words on your screen."
        near = closest(lines, phrase)
        return False, (f"I read {len(lines)} lines on your screen and \"{phrase}\" isn't in them"
                       + (f". The closest is \"{near}\"." if near else
                          ". It may be scrolled out of view or on another workspace.")
                       + " Say \"try again\" when it's showing.")
    x, y, w, h = (v / scale for v in min(found, key=lambda b: (b[1], b[0])))
    surface.send("pointAt", output, max(0, x), max(0, y), w, h, shown[:40], int(ttl_ms), 0)
    more = len(found) - 1
    return True, (f"There, I've circled \"{shown}\"."
                  + (f" It's on the screen {more} more time{'s' if more > 1 else ''}; that's the top one." if more else ""))
