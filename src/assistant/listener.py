"""A local second pair of ears for her own voice.

The speech gate (tts.py) only plays a render that provably says the reply. The
proof used to be the transcript Gemini sends with the audio, and Gemini often
sends none, so good audio was muted. Here a local Whisper hears the audio
itself. No network, no quota, and no model download: a machine without the
model simply cannot confirm, and the render stays refused.

Whisper is a listener, not a proof-reader. It writes "3" for "three" and
"Darryl" for "Darrel", so `same_speech` compares what was SAID: numbers are
normalised, and an isolated sound-alike word is accepted. A changed number, a
changed or dropped negation, or a missing or added word is never accepted.
"""

from __future__ import annotations

import io
import re
import threading
import unicodedata
import wave
from difflib import SequenceMatcher

_UNITS = {w: i for i, w in enumerate(
    ("zero one two three four five six seven eight nine ten eleven twelve thirteen "
     "fourteen fifteen sixteen seventeen eighteen nineteen").split())}
_TENS = {w: (i + 2) * 10 for i, w in enumerate(
    "twenty thirty forty fifty sixty seventy eighty ninety".split())}
_SCALE = {"hundred": 100, "thousand": 1000, "million": 1_000_000}
_CRITICAL = frozenset(
    "no not never cannot cant dont wont didnt doesnt isnt arent wasnt couldnt shouldnt "
    "wouldnt havent hasnt nothing none yes am pm si hapana ndiyo".split())
_SPOKEN_SIGNS = (("%", " percent "), ("&", " and "), ("°c", " degrees celsius "),
                 ("°", " degrees "), ("+", " plus "), ("=", " equals "))


def _join_numbers(words: list[str]) -> list[str]:
    """"six hundred" -> "600", "six fifty four" -> "6 54", then digits run on."""
    out: list[str] = []
    i = 0
    while i < len(words):
        if words[i] not in _UNITS and words[i] not in _TENS:
            out.append(words[i])
            i += 1
            continue
        total = current = 0
        last = ""
        while i < len(words):
            word = words[i]
            if word in _UNITS:
                if last == "unit" or (last == "ten" and _UNITS[word] > 9):
                    break
                current += _UNITS[word]
                last = "unit"
            elif word in _TENS:
                if last in ("unit", "ten"):
                    break
                current += _TENS[word]
                last = "ten"
            elif word in _SCALE:
                current = max(1, current) * _SCALE[word]
                if word != "hundred":
                    total, current = total + current, 0
                last = "scale"
            elif word == "and" and last == "scale" and i + 1 < len(words) and (
                    words[i + 1] in _UNITS or words[i + 1] in _TENS):
                pass
            else:
                break
            i += 1
        out.append(str(total + current))
    return out


def spoken_words(text: str) -> list[str]:
    """The words of `text` as they are heard: no punctuation, numbers as digits."""
    value = unicodedata.normalize("NFKC", str(text or "")).casefold()
    value = re.sub(r"[\u2019'`]", "", value)
    value = re.sub(r"\b([ap])\.\s?m\b\.?", r"\1m", value)
    value = re.sub(r"(?<=\d),(?=\d{3}\b)", "", value)
    value = re.sub(r"(\d+):00\b", r"\1", value)
    for sign, said in _SPOKEN_SIGNS:
        value = value.replace(sign, said)
    value = re.sub(r"(?<=\d)(?=[^\W\d_])|(?<=[^\W\d_])(?=\d)", " ", value)
    words = _join_numbers(re.findall(r"[^\W_]+", value))
    joined: list[str] = []
    for word in words:
        # "6:54", "6 54" and "654" are one heard thing.
        if joined and word.isdigit() and joined[-1].isdigit():
            joined[-1] += word
        else:
            joined.append(word)
    return joined


def _sounds(word: str) -> str:
    """The consonants, as heard. Vowels are what spellings disagree on."""
    for spelt, said in (("ph", "f"), ("ck", "k"), ("c", "k"), ("z", "s"), ("q", "k")):
        word = word.replace(spelt, said)
    return word[:1] + re.sub(r"(.)\1+", r"\1", re.sub(r"[aeiouyhw]", "", word[1:]))


#: How a transcriber writes her name. Only ever accepted where the text says it.
_HER_NAME = frozenset({"alaria", "ellaria", "hilaria", "hillaria", "ilaria", "illaria",
                       "elariah", "elarya", "eliria", "aleria", "eleria", "olaria"})


_HER_NEW_NAME = frozenset({"tima", "tiemma", "tiyema", "teema", "teemma", "tiama", "tema", "teama", "tama"})


#: What the voice is handed for her name. "Tiema" comes out as "Tima" about half
#: the time, even when told how to say it; this never did (2026-12-26).
_SAID = "Tee-Emma"
_SAID_BACK = re.compile(r"\b(?:tee|t|ti)\W{0,2}emm?ah?\b|\bt\W{0,2}m(?:\W{0,2}[ai])?\b\.?|\bt-?e-?m-?a\b|\btemma\b", re.IGNORECASE)


def say_as(text: str) -> str:
    """`text` spelled the way the voice must read it."""
    return re.sub(r"\bTiema\b", _SAID, text, flags=re.IGNORECASE)


def as_written(source: str, heard: str) -> str:
    """`heard` with her name spelled properly, where `source` has it."""
    return _SAID_BACK.sub("Tiema", heard) if heard and re.search(r"\btiema\b", source, re.IGNORECASE) else heard


def _alike(a: str, b: str) -> bool:
    """Could these be the same sounds spelled two ways? ("Darrel" / "Darryl")

    Spelling likeness alone is not enough: "Thursday" and "Tuesday", or "moved"
    and "removed", look alike and mean different things.
    """
    if a == b or (a == "elaria" and b in _HER_NAME) or (a == "tiema" and b in _HER_NEW_NAME):
        return True
    if a in _CRITICAL or b in _CRITICAL or min(len(a), len(b)) < 4:
        return False
    return (_sounds(a) == _sounds(b)
            and SequenceMatcher(None, a, b, autojunk=False).ratio() >= 0.72)


def _letters(text: str) -> str:
    return re.sub(r"[\W_]+", "", unicodedata.normalize("NFKC", str(text or "")).casefold())


#: Kiswahili verbs carry their subject and tense in front: ni-me-fungua.
_SW_VERB = re.compile(r"(?:ni|u|a|tu|m|wa|i|ya|ki|vi)(?:na|ta|me|li|nge|ki)[a-z]{3,}|(?:si|ha|hai|hatu|hawa|hu)(?:ta|ja|ku)[a-z]{3,}")
_SW_WORDS = frozenset("sawa ni na ya wa kwa za la cha si yako yangu tu pia sana vizuri poa mambo".split())


def is_swahili(text: str) -> bool:
    """Mostly Kiswahili, so English ears would mishear it."""
    from .cleanup import SW_MARKERS

    words = re.findall(r"[a-z]+", str(text or "").lower())
    hits = sum(w in SW_MARKERS or w in _SW_WORDS or bool(_SW_VERB.fullmatch(w)) for w in words)
    return len(words) >= 2 and hits >= 2 and hits / len(words) >= 0.4


def same_swahili(source: str, heard: str) -> bool:
    """The small model hears the sounds well (0.92 to 1.0 measured) and puts the
    spaces anywhere, so the letters are compared. An answer instead of a reading
    shares about half of them."""
    return SequenceMatcher(None, _letters(source), _letters(heard), autojunk=False).ratio() >= 0.88


def same_speech(source: str, heard: str) -> tuple[bool, str]:
    """Is `heard` a listener's account of someone reading `source` aloud?"""
    heard = as_written(source, heard)
    want, got = spoken_words(source), spoken_words(heard)
    if not want or not got:
        return False, "nothing to compare"
    if "".join(want) == "".join(got) or _letters(source) == _letters(heard):
        return True, "the same words"
    allowed = max(1, len(want) // 6)
    odd = 0
    for op, i1, i2, j1, j2 in SequenceMatcher(None, want, got, autojunk=False).get_opcodes():
        if op == "equal":
            continue
        left, right = want[i1:i2], got[j1:j2]
        # "every one" / "everyone": the same sounds split differently.
        if left and right and _alike("".join(left), "".join(right)) and not (
                set(left) | set(right)) & _CRITICAL and not any(
                w.isdigit() for w in left + right):
            odd += 1
            continue
        return False, f"heard {' '.join(right) or 'nothing'!r} for {' '.join(left) or 'nothing'!r}"
    if odd > allowed:
        return False, f"{odd} words sounded different"
    return True, "the same words, spelled by ear"


def listen_for(listener, pcm: bytes, sample_rate: int, good) -> str | None:
    """A quick listen, and a full one unless `good` already likes what it heard.

    The quick one mishears short clips. It only ever saves time on a yes; it
    never decides a no.
    """
    quick = getattr(listener, "quick", None)
    if quick is not None:
        heard = quick(pcm, sample_rate)
        if heard and good(heard):
            return heard
    return listener.hear(pcm, sample_rate)


class LocalListener:
    """Whisper on this machine, loaded once and kept."""

    def __init__(self, config=None, *, model=None):
        settings = config.section("asr") if config else {}
        self.model_name = str(settings.get("voice_check_model", "tiny.en"))
        self.threads = 4
        self._model = model
        self._why = ""
        self._lock = threading.Lock()

    def _load(self):
        if self._model is None and not self._why:
            for name in dict.fromkeys((self.model_name, "base")):
                try:
                    from faster_whisper import WhisperModel

                    self._model = WhisperModel(
                        name, device="cpu", compute_type="int8",
                        cpu_threads=self.threads, local_files_only=True)
                    self.model_name, self._why = name, ""
                    break
                except Exception as exc:  # no engine or no model: she cannot confirm
                    self._why = f"{type(exc).__name__}: {exc}"[:160]
        return self._model

    #: Knows Kiswahili; loaded the first time she speaks it.
    _polyglot: LocalListener | None = None

    def hear_swahili(self, pcm: bytes, sample_rate: int) -> str | None:
        if self._polyglot is None:
            self._polyglot = LocalListener()
            self._polyglot.model_name, self._polyglot.language = "base", "sw"
        return self._polyglot.hear(pcm, sample_rate)

    language = "en"

    def quick(self, pcm: bytes, sample_rate: int) -> str | None:
        """`hear` in under half the time, and wrong more often: see `listen_for`."""
        return self.hear(pcm, sample_rate, trim=True)

    def hear(self, pcm: bytes, sample_rate: int, *, trim: bool = False) -> str | None:
        """What the audio says, or None when this machine cannot listen."""
        buffer = io.BytesIO()
        with wave.open(buffer, "wb") as out:
            out.setnchannels(1)
            out.setsampwidth(2)
            out.setframerate(int(sample_rate))
            out.writeframes(pcm)
        with self._lock:
            model = self._load()
            if model is None:
                return None
            try:
                seconds = len(pcm) / 2 / sample_rate
                self._look_only_at(model, seconds if trim else 30.0)
                segments, _info = model.transcribe(
                    io.BytesIO(buffer.getvalue()), language=self.language, beam_size=1,
                    without_timestamps=True, condition_on_previous_text=False,
                    temperature=0.0, chunk_length=10 if len(pcm) < sample_rate * 18
                    else None,
                    max_new_tokens=int(seconds * 7) + 8 if trim else None)
                return " ".join(str(s.text).strip() for s in segments).strip()
            except Exception as exc:
                self._why = f"{type(exc).__name__}: {exc}"[:160]
                return None

    #: Silence kept after the speech, and the least it can make sense of.
    TAIL_S, LEAST_S = 2.0, 7.0

    def _look_only_at(self, model, seconds: float) -> None:
        """Skip the padding: the encoder is handed 30 s however short the clip is."""
        encode = getattr(type(model), "encode", None)
        if encode is None:                      # a stand-in without an encoder
            return
        frames = min(3000, int(max(self.LEAST_S, seconds + self.TAIL_S) * 50) * 2)
        model.encode = lambda features: encode(model, features[..., :frames])

    @property
    def available(self) -> bool:
        with self._lock:
            return self._load() is not None

    @property
    def why_not(self) -> str:
        return self._why
