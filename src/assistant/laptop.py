"""The laptop itself: how it is doing, and its everyday switches.

Facts are read from the system each time, never remembered or guessed. What
cuts her off or loses work (Wi-Fi off, restart, shut down, log out) is asked
about first by `desk`; nothing here decides that by itself.
"""

from __future__ import annotations

import os
import re
import shutil
import time
from pathlib import Path

_I = re.IGNORECASE
_MY = r"(?:(?:the|my|this|your)\s+)?"
_BOX = rf"{_MY}(?:laptop|computer|pc|machine|system)"


def _p(pattern: str) -> re.Pattern:
    return re.compile(rf"(?:{pattern})$", _I)


_FACTS = (
    ("battery", _p(rf"(?:what(?:'s| is)|how(?:'s| is)|how much|check)\s+(?:is\s+)?{_MY}(?:laptop(?:'s)?\s+)?(?:battery|charge)(?:\s+(?:at|level|percentage|is|do i have|have i got|left|like|doing|life|looking|now))*"
                   rf"|(?:is\s+{_BOX}|am i|is it)\s+(?:charging|plugged in|fully charged)|{_MY}battery(?:\s+(?:level|percentage|life))?"
                   r"|how long (?:will|does) (?:the |my )?battery (?:last|have)(?: left)?")),
    ("storage", _p(rf"how much\s+(?:free\s+)?(?:storage|space|disk(?:\s+space)?)(?:\s+(?:do i have|have i got|is|there|left|free|on {_BOX}))*|(?:am i|is {_BOX})\s+(?:running\s+)?(?:out of|low on)\s+(?:storage|space)|check\s+{_MY}(?:storage|disk(?: space)?)")),
    ("memory", _p(rf"(?:what(?:'s| is)|which app(?:s)?(?: is| are)?)\s+(?:eating|using|taking|hogging)(?:\s+up)?\s+(?:all\s+)?(?:the\s+most\s+)?{_MY}(?:ram|memory)|how much\s+(?:free\s+)?(?:ram|memory)(?:\s+(?:do i have|is|left|free|in use|being used|am i using))*")),
    ("heat", _p(rf"how hot is\s+(?:{_BOX}|it|{_MY}cpu)|(?:is\s+)?{_BOX}\s+(?:over\s?heating|hot|too hot)|what(?:'s| is)\s+{_MY}(?:cpu\s+|laptop(?:'s)?\s+)?temperature")),
    ("slow", _p(rf"why is\s+(?:{_BOX}|it|everything)\s+(?:so\s+|being\s+)*(?:slow|laggy|lagging|hot|loud)|what(?:'s| is)\s+(?:slowing|making)\s+{_BOX}(?:\s+(?:down|slow))?|what(?:'s| is)\s+(?:using|eating)\s+(?:up\s+)?{_MY}(?:cpu|processor)")),
    ("song", _p(r"what(?:'s| is)\s+(?:this\s+(?:song|track|music)|(?:the\s+)?(?:name of\s+)?(?:this|the)\s+(?:song|track)(?:\s+called)?|playing(?:\s+right now)?|the song playing)|(?:what|which)\s+(?:song|track|music|video)\s+(?:is\s+(?:this|that|playing|it)|am i (?:listening to|watching))|who(?:'s| is)\s+(?:singing|this (?:song )?by)")),
    ("wifi?", _p(r"(?:what|which)\s+(?:wi-?fi|network)\s+(?:am i|is it|are we)\s+(?:on|using|connected to)|am i\s+(?:online|connected(?:\s+to\s+(?:the\s+)?(?:internet|wi-?fi))?)|is\s+the\s+(?:internet|wi-?fi)\s+(?:working|on|up|down)")),
    ("again", _p(r"(?:say|repeat|tell me)\s+(?:that|it)(?:\s+again)?|come again|what did you (?:just\s+)?say|(?:sorry|pardon)\s*,?\s*what(?: was that| did you say)?")),
)
_SWITCH = _p(rf"(?:turn|switch|put)\s+(?:(?P<a>on|off)\s+{_MY}(?P<x>wi-?\s?fi|bluetooth)|{_MY}(?P<y>wi-?\s?fi|bluetooth)\s+(?P<b>on|off))|(?P<c>enable|disable)\s+{_MY}(?P<z>wi-?\s?fi|bluetooth)")
_LOCK = _p(rf"lock\s+(?:{_BOX}|{_MY}screen|it|up)(?:\s+(?:up|down))?")
_POWER = _p(rf"(?P<off>(?:shut|power)\s*(?:down|off)(?:\s+{_BOX})?|(?:shut|turn|switch|power)\s+(?:{_BOX}\s+(?:down|off)|off\s+{_BOX}))"
            rf"|(?P<again>(?:restart|reboot)(?:\s+{_BOX})?)|(?P<out>log\s*(?:me\s+)?(?:out|off)|sign (?:me )?out of {_BOX})|(?P<sleep>(?:put\s+{_BOX}\s+to\s+sleep|suspend(?:\s+{_BOX})?))")
_THIS = _p(r"(?:close|quit)\s+(?:this|the|the current|that)\s+(?:window|app)")
_SIDE = _p(r"(?:go\s+to\s+|switch\s+to\s+|move\s+to\s+)?(?:the\s+)?(?P<way>next|previous|last)\s+(?:workspace|desktop)")
_SNOOZE = _p(r"snooze(?:\s+(?:that|it|this|the (?:alarm|reminder)))?(?:\s+for)?(?:\s+(?P<n>\d+|a|an|five|ten|fifteen|twenty|thirty)\s*(?P<u>min(?:ute)?s?|hours?))?")
_WORDS = {"a": 1, "an": 1, "five": 5, "ten": 10, "fifteen": 15, "twenty": 20, "thirty": 30}


def parse(ask: str) -> tuple[str, dict] | None:
    """(what, details) when `ask` is about the laptop."""
    for what, rule in _FACTS:
        if rule.match(ask):
            return what, {}
    if m := _SWITCH.match(ask):
        thing = (m["x"] or m["y"] or m["z"]).lower()
        return "switch", {"thing": "bluetooth" if thing == "bluetooth" else "wifi", "on": (m["a"] or m["b"] or m["c"]).lower() in ("on", "enable")}
    if _LOCK.match(ask):
        return "lock", {}
    if m := _POWER.match(ask):
        return "power", {"how": next(k for k, said in m.groupdict().items() if said)}
    if _THIS.match(ask):
        return "close this", {}
    if m := _SIDE.match(ask):
        return "side", {"way": 1 if m["way"].lower() == "next" else -1}
    if m := _SNOOZE.match(ask):
        n = 10 if not m["n"] else _WORDS.get(m["n"].lower()) or int(m["n"])
        return "snooze", {"minutes": n * (60 if (m["u"] or "").lower().startswith("hour") else 1)}
    return None


# -- how it is doing --------------------------------------------------------------
def _read(path: Path) -> str:
    try:
        return path.read_text().strip()
    except OSError:
        return ""


def battery(root: Path = Path("/sys/class/power_supply")) -> str:
    pack = next((p for p in sorted(root.glob("BAT*")) if _read(p / "capacity")), None)
    if pack is None:
        return "I can't see a battery."
    level, state = _read(pack / "capacity"), _read(pack / "status").lower()
    now, rate = (next((float(v) for name in names if (v := _read(pack / name))), 0.0)
                 for names in (("energy_now", "charge_now"), ("power_now", "current_now")))
    if state == "discharging":
        hours = now / rate if rate else 0
        left = "" if not 0 < hours < 48 else f", about {_span(hours)} left"
        return f"Battery's at {level} percent{left}."
    plugged = {"charging": "and charging", "full": "and full", "not charging": "and plugged in, but not charging"}.get(state, "")
    return f"Battery's at {level} percent {plugged}".strip() + "."


def _span(hours: float) -> str:
    minutes = max(5, round(hours * 12) * 5)
    whole, rest = divmod(minutes, 60)
    parts = [f"{whole} hour{'s' * (whole != 1)}"] * bool(whole) + [f"{rest} minutes"] * bool(rest)
    return " and ".join(parts)


def storage() -> str:
    disk = shutil.disk_usage(Path.home())
    return f"{disk.free / 1e9:.0f} gigabytes free out of {disk.total / 1e9:.0f}." + (" That's getting low." if disk.free < disk.total * 0.1 else "")


def _by_app(run, column: str) -> list[tuple[str, float]]:
    """Programs with all their processes added up, biggest first."""
    code, out = run(["ps", "-eo", f"{column}=,comm="])
    total: dict[str, float] = {}
    for line in out.splitlines() if code == 0 else ():
        size, _, name = line.strip().partition(" ")
        name = name.strip().split("/")[-1]
        try:
            total[name] = total.get(name, 0) + float(size)
        except ValueError:
            continue
    return sorted(total.items(), key=lambda one: -one[1])


_NAMES = {"chrome": "Chrome", "firefox": "Firefox", "code": "VS Code", "assistd": "me", "vlc": "VLC", "kitty": "the terminal",
          "claude": "Claude", "node": "Node", "java": "Java", "python3": "Python", "python": "Python", "spotify": "Spotify"}


def _called(name: str) -> str:
    return _NAMES.get(name.lower(), name)


def memory(run) -> str:
    kb = {k: int(v) for k, v in re.findall(r"^(\w+):\s+(\d+)", _read(Path("/proc/meminfo")), re.M)}
    if not kb.get("MemTotal"):
        return "I couldn't read the memory."
    free = f"{kb.get('MemAvailable', 0) / 1048576:.1f} of {kb['MemTotal'] / 1048576:.1f} gigabytes of memory are free."
    top = [f"{_called(name)} with {size / 1048576:.1f}" for name, size in _by_app(run, "rss")[:2] if size > 200_000]
    return free + (f" The most goes to {' and '.join(top)}." if top else "")


def heat(root: Path = Path("/sys/class/hwmon")) -> str:
    for chip in sorted(root.glob("hwmon*")):
        if _read(chip / "name") in ("coretemp", "k10temp", "zenpower"):
            try:
                now = int(_read(chip / "temp1_input")) / 1000
            except ValueError:
                continue
            return f"The processor is at {now:.0f} degrees. " + ("That's hot." if now >= 85 else "Warm, but fine." if now >= 65 else "That's fine.")
    return "I can't read the temperature."


def _busiest(run) -> list[tuple[str, float]]:
    # The first round of `top` is an average since the start; the second is now.
    code, out = run(["top", "-b", "-n", "2", "-d", "0.6", "-w", "200"])
    total: dict[str, float] = {}
    for line in out.rpartition("%CPU")[2].splitlines()[1:] if code == 0 else ():
        bits = line.split()
        if len(bits) >= 12 and bits[8].replace(".", "").isdigit():
            total[bits[11]] = total.get(bits[11], 0) + float(bits[8])
    total.pop("top", None)
    return sorted(total.items(), key=lambda one: -one[1])


def slow(run) -> str:
    said = [f"{_called(name)} at {load:.0f} percent of one core" for name, load in _busiest(run)[:2] if load >= 25]
    kb = {k: int(v) for k, v in re.findall(r"^(\w+):\s+(\d+)", _read(Path("/proc/meminfo")), re.M)}
    tight = kb.get("MemAvailable", 1 << 30) < 900_000
    return " ".join(filter(None, (
        f"Busiest right now: {' and '.join(said)}." if said else "Nothing is working the processor hard right now.",
        "Memory is nearly full too, so closing something would help." if tight else "",
        heat())))


def song(run) -> str:
    code, out = run(["playerctl", "-a", "metadata", "--format", "{{status}}\t{{title}}\t{{artist}}"])
    rows = [row.split("\t") for row in out.splitlines() if row.count("\t") == 2] if code == 0 else []
    row = next((r for r in rows if r[0] == "Playing" and r[1]), None)
    if row is None:
        return "Nothing is playing that I can see."
    return f"That's {row[1]}" + (f" by {row[2]}." if row[2] else ".")


def wifi(run) -> str:
    code, out = run(["nmcli", "-t", "-f", "ACTIVE,SIGNAL,SSID", "dev", "wifi", "list", "--rescan", "no"])
    row = next((r.split(":", 2) for r in out.splitlines() if r.startswith("yes:")), None) if code == 0 else None
    code, state = run(["nmcli", "-t", "networking", "connectivity"])
    online = state.strip() == "full" if code == 0 else None
    if row is None:
        return "You're online, but not over Wi-Fi." if online else "You're not on any Wi-Fi."
    return f"You're on {row[2]}, signal {row[1]} percent" + (", and the internet works." if online else ", but the internet isn't working.")


# -- its switches -----------------------------------------------------------------
def switch(run, thing: str, on: bool) -> tuple[str, bool]:
    word, name = "on" if on else "off", "Bluetooth" if thing == "bluetooth" else "Wi-Fi"
    if thing == "bluetooth":
        if on:
            run(["rfkill", "unblock", "bluetooth"])
        run(["bluetoothctl", "power", word])
        ask, good = ["bluetoothctl", "show"], f"Powered: {'yes' if on else 'no'}"
    else:
        run(["nmcli", "radio", "wifi", word])
        ask, good = ["nmcli", "radio", "wifi"], "enabled" if on else "disabled"
    for _ in range(8):                                      # it says so when it's true
        if good in run(ask)[1]:
            return f"{name} is {word}.", True
        time.sleep(0.25)
    return f"{name} didn't turn {word}.", False


#: What to say, and the command. Each waits a moment so she can finish speaking.
POWER = {"off": ("Shut the laptop down? Anything unsaved will be lost.", "Shutting down.", ["systemctl", "poweroff"]),
         "again": ("Restart the laptop? Anything unsaved will be lost.", "Restarting.", ["systemctl", "reboot"]),
         "out": ("Log you out? Every window will close.", "Logging you out.", ["loginctl", "terminate-session"]),
         "sleep": ("", "Going to sleep.", ["systemctl", "suspend"])}


def power(run, how: str) -> tuple[str, bool]:
    what = list(POWER[how][2])
    if how == "out":
        # She runs outside the desktop's own session, so it has to be named.
        seat = next((bits[0] for line in run(["loginctl", "list-sessions", "--no-legend"])[1].splitlines()
                     if len(bits := line.split()) > 3 and bits[1] == str(os.getuid()) and bits[3].startswith("seat")), None)
        if seat is None:
            return "I can't tell which session is yours, so I left it.", False
        what.append(seat)
    code, out = run(["systemd-run", "--user", "--collect", "--quiet", "--on-active=5", "--timer-property=AccuracySec=100ms", *what])
    return (POWER[how][1], True) if code == 0 else (f"That didn't work: {out.strip()[:100] or 'the system refused it'}.", False)
