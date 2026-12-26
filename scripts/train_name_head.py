#!/usr/bin/env python3
"""Teach the wake word a new name on this laptop: features, then a small head.

    PYTHONPATH=<dirs holding onnx and espeakng_loader> python scripts/train_name_head.py say 0 4
    ... said 0 4 | near 0 4 | heard 0 4 | takes 0 1 | clips 0 2 | clipsnear 0 1
    ... fit [--hold K] [--bar 0.7]

`--bar` is the score that should count as a call; it is moved to `ASKED`, the bar
(`[hotword] call_threshold`) her older name already uses, so one setting serves both.

Each line makes numbers only (`~/.cache/elaria-train/<name>/*.npz`); no audio is
kept. Everything goes through `OpenWakeWordModel.head_inputs`, the path the
microphone takes. `train_elaria_head.py` has the synthesiser and the network.
"""
from __future__ import annotations

import glob
import subprocess
import sys
import tempfile
import time
import wave
import zipfile
from pathlib import Path

import numpy as np

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "src"), str(ROOT / "scripts")]
import train_elaria_head as T  # noqa: E402

from assistant.wake_guard import OpenWakeWordModel  # noqa: E402

NAME = "tiema"
HOME = Path.home()
OUT = HOME / ".cache/elaria-train" / NAME
DATA = HOME / ".local/share/assistant"
SR, WIN = 16000, 16000
ASKED = .95
#: Tee-eh-ma, spelled for the voices of each language.
SPELLED = {"en": ("Tee-emma", "Tee-ehma", "Tee-emmah"), "sw": ("Tiema", "Tiema"), "it": ("Tiema",), "es": ("Tiema",)}
AFTER = ("", "", "", "what time is it", "open youtube", "remind me later", "turn it down", "saa ngapi", "how are you", "stop")
BEFORE = ("", "", "", "", "hey", "okay", "hi")
NEAR = {
    "en": ("Teema", "Tema", "Teema", "Tema", "hey Teema", "Teemah", "Emma", "team", "see Emma", "the Emma", "T M A", "Tina", "cinema", "dilemma", "enigma", "Fatima", "tea and a", "team of", "teacher",
           "to him a", "he met a", "theme", "Tim", "Tia", "schema", "stamina", "tell Emma", "tee them up", "seem a", "demo", "Gemma", "Selma",
           "my team are here", "see them all", "the emails", "tomorrow", "item a", "T-Mobile", "it seems a bit off", "Emma said the team was late",
           "I think he may", "tea, maybe", "maybe", "Elena", "Tiana", "Tiara", "three men", "be a man", "enema", "system", "time out"),
    "sw": ("tima", "tema", "hei tima", "sema", "njema", "mapema", "neema", "hema", "vyema", "mama", "tena", "tia", "timu", "tema", "kiama", "nyama", "tamu", "habari njema",
           "sema tena", "asubuhi njema", "usiku mwema", "mwema", "anasema", "tunasema", "nilisema", "kusema", "alisema hivyo", "tima", "dilema",
           "mapema sana", "kitu chema", "chema", "ni mapema", "wewe sema", "ametema", "simama", "lazima", "tazama", "ndio mama", "hatima"),
}
_model = OpenWakeWordModel.load(ROOT / "models/elaria_head.onnx", ROOT / "models/melspectrogram.onnx", ROOT / "models/embedding_model.onnx")


def voices(langs) -> list[str]:
    import espeakng_loader
    base = Path(espeakng_loader.get_data_path()) / "voices" / "!v"
    lib, ok = T.espeak_init(), []
    accents = [a for lang in langs for a in (("en-us", "en-gb", "en-gb-x-rp", "en-029") if lang == "en" else (lang,))]
    for accent in accents:
        for kind in sorted(p.name for p in base.iterdir()):
            if lib.espeak_SetVoiceByName(f"{accent}+{kind}".encode()) == 0:
                ok.append(f"{accent}+{kind}")
    return ok


def spoken(rng, text, voice):
    x = T.say(text, voice, int(rng.integers(120, 215)), int(rng.integers(20, 80)), 100)
    x = T.resample(x, T.SR_SYNTH, SR)
    loud = np.nonzero(np.abs(x) > .02 * np.abs(x).max())[0]
    return x[loud[0]:loud[-1] + 1] if len(loud) else x


def room(rng, n):
    kind = rng.integers(0, 4)
    bed = T.room_tone(n, rng) if kind < 2 else T.pink(n, rng) if kind == 2 else T.music_bed(n, rng)
    return bed / (np.sqrt((bed ** 2).mean()) + 1e-9)


def echo(rng, x):
    if rng.random() < .5:
        return x
    n = int(SR * rng.uniform(.05, .3))
    tail = rng.normal(size=n) * np.exp(-np.arange(n) / (n / 5)) * rng.uniform(.05, .3)
    tail[0] = 1
    return np.convolve(x, tail)[:len(x) + n // 3]


def heard(rng, x, end) -> np.ndarray | None:
    """The head's view of the second that ends at sample `end`, in a room."""
    x = np.concatenate([np.zeros(WIN), x, np.zeros(WIN)])
    x = x[end:end + WIN]                       # end is counted without the lead-in
    level = 10 ** rng.uniform(-2.2, -.6)
    x = x / (np.abs(x).max() + 1e-9) * level + room(rng, WIN) * level * 10 ** (-rng.uniform(6, 32) / 20)
    return _model.head_inputs((np.clip(x, -1, 1) * 32767).astype("<i2").tobytes())


def say(part, parts, rng, until):
    """The name, by a few hundred made-up voices, whole in the window."""
    pool = [(lang, v) for lang in SPELLED for v in voices((lang,))]
    rng2 = np.random.default_rng(1)
    rng2.shuffle(pool)
    rows, who = [], []
    while time.time() < until:
        n = int(rng.integers(0, len(pool)))
        lang, voice = pool[n]
        name = echo(rng, spoken(rng, str(rng.choice(SPELLED[lang])), voice))
        before, after = str(rng.choice(BEFORE)), str(rng.choice(AFTER))
        lead = np.concatenate([spoken(rng, before, voice), np.zeros(int(rng.integers(0, 1600)))]) if before else np.zeros(0)
        whole = np.concatenate([lead, name] + ([np.zeros(int(rng.integers(0, 3200))), spoken(rng, after, voice)] if after else []))
        if len(name) > .95 * WIN:
            continue
        for _ in range(3):
            end = len(lead) + len(name) + int(rng.integers(-800, max(-799, min(5600, WIN - len(name)))))
            rows.append(heard(rng, whole, end))
            who.append(n)
    return {"x": np.array(rows, np.float32), "g": np.array(who)}


def near(part, parts, rng, until):
    """What sounds like it and isn't, and pieces of the name itself."""
    pool = {lang: voices((lang,)) for lang in NEAR}
    rows, who = [], []
    while time.time() < until:
        lang = "sw" if rng.random() < .5 else "en"
        n = int(rng.integers(0, len(pool[lang])))
        voice = pool[lang][n]
        if rng.random() < .15:                # half of the name is not the name
            x = spoken(rng, str(rng.choice(SPELLED[lang])), voice)
            cut = int(len(x) * rng.uniform(.3, .55))
            x = x[:cut] if rng.random() < .5 else x[-cut:]
        else:
            x = np.concatenate([p for w in rng.choice(NEAR[lang], 2) for p in (spoken(rng, str(w), voice), np.zeros(int(rng.integers(0, 4000))))])
        x = echo(rng, x)
        for end in range(int(rng.integers(3000, 6000)), len(x) + 4000, 3840):
            rows.append(heard(rng, x, end))
            who.append(n)
    return {"x": np.array(rows, np.float32), "g": np.array(who)}


def stream(pcm) -> list:
    """Every 80 ms of a recording, as the microphone path would see it."""
    e = _model.embedding_frames(pcm)
    return [] if e is None or len(e) < 3 else [np.stack([e[i], e[i], e[i + 1], e[i + 2]]) for i in range(len(e) - 2)]


def said(part, parts, rng, until):
    """The owner's own talk, which never holds the new name: old recordings and voice notes."""
    rows, who = [], []
    files = sorted(glob.glob(str(DATA / "audio/*.wav"))) + sorted(glob.glob(str(DATA / "persona/name-takes/*.wav")))
    for n, f in enumerate(files):
        if n % parts == part and time.time() < until:
            with wave.open(f) as w:
                got = stream(w.readframes(min(w.getnframes(), SR * 60)))
            rows += got
            who += [n] * len(got)
    notes = next(iter(glob.glob(str(HOME / "Downloads/voice notes*.zip"))), None)
    if notes:
        with zipfile.ZipFile(notes) as z, tempfile.TemporaryDirectory(dir=OUT) as folder:
            names = sorted(n for n in z.namelist() if n.endswith(".opus") and "/" not in n)
            np.random.default_rng(4).shuffle(names)
            for n, name in enumerate(names):
                if n % parts != part or time.time() > until:
                    continue
                (Path(folder) / "a.opus").write_bytes(z.read(name))
                pcm = subprocess.run(["ffmpeg", "-v", "error", "-i", f"{folder}/a.opus", "-t", "30", "-ac", "1", "-ar", "16000", "-f", "s16le", "-"],
                                     capture_output=True, timeout=30, check=False).stdout
                got = stream(pcm)
                rows += got
                who += [1000 + n] * len(got)
    return {"x": np.array(rows, np.float16), "g": np.array(who)}


def clips(part, parts, rng, until, kind="n"):
    """Natural voices from `OUT/clips` (<voice>-n0.npy says the name, -q0 its lookalikes), faster, slower, higher and lower."""
    files = sorted((OUT / "clips").glob(f"*-{kind}*.npy"))
    names = sorted({f.name.split("-")[0] for f in files})
    rows, who = [], []
    while time.time() < until:
        f = files[int(rng.integers(0, len(files)))]
        x = np.load(f).astype(float)
        speed = rng.uniform(.82, 1.22)
        x = np.interp(np.arange(0, len(x) - 1, speed), np.arange(len(x)), x)
        loud = np.nonzero(np.abs(x) > .04 * np.abs(x).max())[0]
        x = echo(rng, x[loud[0]:loud[-1] + 1])
        ends = [loud[-1] - loud[0] + int(rng.integers(-800, 5000)) for _ in range(3)] if kind == "n" else range(int(rng.integers(3000, 6000)), len(x) + 4000, 2560)
        for end in ends:
            rows.append(heard(rng, x, int(end)))
            who.append(names.index(f.name.split("-")[0]))
    return {"x": np.array(rows, np.float32), "g": np.array(who)}


def clipsnear(part, parts, rng, until):
    return clips(part, parts, rng, until, "q")


def takes(part, parts, rng, until):
    """The owner calling the name, in many rooms: the ones that count."""
    rows, who = [], []
    files = sorted(glob.glob(str(DATA / f"persona/{NAME}-takes/*.wav")))
    if not files:
        raise SystemExit("no recordings yet: assist hotword learn")
    from assistant.capture import frame_rms
    from assistant.denoise import Denoiser
    while time.time() < until:
        for n, f in enumerate(files):
            with wave.open(f) as w:
                pcm = w.readframes(w.getnframes())
            clean = Denoiser()
            levels = np.array([frame_rms(clean.feed(pcm[i:i + 960])) for i in range(0, len(pcm) - 959, 960)])
            voiced = np.nonzero(levels >= max(.004, levels.max() * .15))[0]
            if not len(voiced):
                continue
            x, last = np.frombuffer(pcm, "<i2").astype(float) / 32768, (voiced[-1]) * 480
            for _ in range(6):
                rows.append(heard(rng, x, int(last + rng.integers(-600, 4000))))
                who.append(n)
    return {"x": np.array(rows, np.float32), "g": np.array(who)}


def alarms(score, bar) -> int:
    count, last = 0, -99
    for i in np.nonzero(score >= bar)[0]:
        if i - last > 38:                      # three seconds apart
            count, last = count + 1, i
    return count


def fit(hold: int | None, bar: float = ASKED) -> None:
    """Train, then put back whatever still fools it. `hold` keeps some voices and hours for a fair test."""
    def load(kind):
        found = [np.load(f) for f in sorted(OUT.glob(f"{kind}-*.npz"))]
        return (np.concatenate([f["x"] for f in found]).reshape(-1, 384), np.concatenate([f["g"] + 10000 * i * (kind == "takes") for i, f in enumerate(found)])
                ) if found else (np.zeros((0, 384), np.float32), np.zeros(0, int))
    rng = np.random.default_rng(9)
    sx, sg = load("say")
    cx, cg = load("clips")
    nx, ng = (np.concatenate(both) for both in zip(load("near"), load("clipsnear"), strict=True))
    ox, og = load("said")
    tx, tg = load("takes")
    room_hours = np.load(HOME / ".cache/elaria-train/val.npy", mmap_mode="r").reshape(-1, 96)
    cut = int(len(room_hours) * (.65 if hold is not None else 1))

    def win(i):
        return np.concatenate([room_hours[i], room_hours[i], room_hours[i + 1], room_hours[i + 2]], 1).astype(np.float32)
    out = lambda g, k=4: np.zeros(len(g), bool) if hold is None else g % k == hold  # noqa: E731
    P = np.concatenate([sx[~out(sg)]] + [cx[~out(cg)]] * 2 + [tx[~out(tg)]] * (4 if len(tx) else 0)).astype(np.float32)
    own, like = ox[~out(og)], nx[~out(ng)]
    hours = np.arange(cut - 2)
    Q = np.concatenate([like, own[rng.permutation(len(own))[:20000]], win(rng.permutation(hours)[:30000])]).astype(np.float32)

    def scored(head, take, n):
        return np.concatenate([head.predict(take(np.arange(i, min(i + 20000, n))).astype(np.float32)) for i in range(0, n, 20000)])

    def make(neg, epochs):
        x, y = np.concatenate([P, neg]), np.r_[np.ones(len(P)), np.zeros(len(neg))]
        val = rng.random(len(x)) < .04
        head = T.Head(384, 192, np.random.default_rng(3))
        head.mean, head.std = x.mean(0), x.std(0) + 1e-6
        T.fit(head, x[~val], y[~val], x[val], y[val], epochs=epochs, batch=512, lr=1.5e-3, l2=8e-4, aug=.1, frames=4)
        return head
    head = make(Q, 4)
    for turn in range(3):
        a, b = scored(head, win, cut - 2), scored(head, lambda i: own[i], len(own))
        hard = np.concatenate([win(np.nonzero(a > .1)[0]), own[b > .1]] + [like[head.predict(like.astype(np.float32)) > .1]] * 3).astype(np.float32)
        print(f"round {turn + 1}: fooled by {len(hard)} moments", flush=True)
        Q = np.concatenate([Q, hard] + ([hard] if turn else []))
        head = make(Q, 6)
    tag = "" if hold is None else f"-hold{hold}"
    T.export_onnx(head, str(OUT / f"head{tag}.onnx"), 4)
    if hold is None:
        head.b3 = head.b3 + np.float32(np.log(ASKED / (1 - ASKED)) - np.log(bar / (1 - bar)))
        T.export_onnx(head, str(OUT / "head.onnx"), 4)
        print("made", OUT / "head.onnx")
        return
    bars = (.5, .7, .8, .9, .95)

    def show(what, values):
        print(f"{what:34}" + "  ".join(f"@{t} {v}" for t, v in zip(bars, values, strict=True)), flush=True)
    for what, x, g in (("made-up voices, unheard", sx, sg), ("natural voices, unheard", cx, cg), ("the owner calling, unheard", tx, tg)):
        if out(g).any():
            p = head.predict(x[out(g)].astype(np.float32))
            show(what, [f"{100 * (p >= t).mean():.0f}%" for t in bars])
    p = head.predict(nx[out(ng)].astype(np.float32))
    show("words like it, wrongly taken", [f"{100 * (p >= t).mean():.1f}%" for t in bars])
    p = scored(head, lambda i: ox[out(og)][i], int(out(og).sum()))
    show(f"his talk ({len(p) * .08 / 60:.0f} min), alarms", [alarms(p, t) for t in bars])
    i = np.arange(cut, len(room_hours) - 2)
    p = np.concatenate([head.predict(win(i[k:k + 20000])) for k in range(0, len(i), 20000)])
    show(f"other sound, alarms per hour ({len(p) * .08 / 3600:.1f} h)", [f"{alarms(p, t) / (len(p) * .08 / 3600):.1f}" for t in bars])


def main() -> None:
    what = sys.argv[1]
    OUT.mkdir(parents=True, exist_ok=True)
    OUT.chmod(0o700)
    if what == "fit":
        fit(int(sys.argv[sys.argv.index("--hold") + 1]) if "--hold" in sys.argv else None,
            float(sys.argv[sys.argv.index("--bar") + 1]) if "--bar" in sys.argv else ASKED)
        return
    part, parts = int(sys.argv[2]), int(sys.argv[3])
    seconds = float(sys.argv[4]) if len(sys.argv) > 4 else 80
    made = {"say": say, "near": near, "said": said, "takes": takes, "clips": clips, "clipsnear": clipsnear}[what](part, parts, np.random.default_rng(100 + part), time.time() + seconds)
    np.savez(OUT / f"{what}-{part}.npz", **made)
    print(what, part, made["x"].shape, "from", len(set(made["g"].tolist())), "voices or files")


if __name__ == "__main__":
    main()
