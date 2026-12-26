"""Loose speech to a command she already has. The model translates; code decides.

`desk.py` understands fixed phrasings. When it finds none and the turn sounds
like a job, a model may rewrite it as commands from the list below. Nothing it
writes is run as such: every line has to parse with the same rules as typed
speech, its details have to come from what was actually said, and anything that
is not trivially undone is read back for a yes first.
"""

from __future__ import annotations

import json
import re

_I = re.IGNORECASE

#: Shown to the model. Each is a form `Desk.parse` accepts (tests hold that).
COMMANDS = (
    ("volume 40 | volume up | volume down | mute | unmute | what's the volume", "sound"),
    ("brightness 60 | brightness up | brightness down | what's the brightness", "screen brightness"),
    ("play | pause | next song | previous song", "whatever is playing"),
    ("open firefox | open youtube", "an app or a well-known site"),
    ("search youtube for lofi beats | search google for flights", "a web search in the browser"),
    ("find budget | open budget.xlsx", "files and folders, by name"),
    ("rename budget.xlsx to budget 2026", "giving one file a new name"),
    ("what's in my downloads | show me my latest download", "looking through folders"),
    ("what projects do i have | what did i work on yesterday", "the user's work"),
    ("remind me at 5pm to call the bank | wake me up at 6am tomorrow | set a timer for 10 minutes",
     "reminders, alarms, timers"),
    ("what reminders do i have | cancel the reminder about the bank", "existing reminders"),
    ("take a screenshot", "a picture of the screen"),
    ("what's my battery at | how much storage do i have left | what's eating my ram | why is my laptop slow | "
     "how hot is my laptop | what song is this | am i online", "how the laptop is doing"),
    ("turn wifi off | turn bluetooth on | lock my laptop | restart my laptop | shut down my laptop", "the laptop itself"),
    ("snooze for 10 minutes | say that again", "a reminder that just rang, or her last words"),
)
SCREEN_COMMANDS = (
    ("switch to firefox | what windows are open", "windows"),
    ("scroll down | scroll up | press escape | press ctrl+w | click Save", "the window in front"),
    ("close firefox", "closing an app"),
)
WHATSAPP_COMMANDS = (("whatsapp mum: i'm on my way", "a WhatsApp message"),)

#: Undone in a second, or only looks. Everything else is read back first.
_AT_ONCE = frozenset({"shut", "inbox", "level", "level?", "mute", "media", "screenshot", "app", "find", "latest",
                      "list", "projects", "worked", "handy", "weather", "can_remind", "remind", "reminders", "reminded", "path"})
_SCREEN_AT_ONCE = frozenset({"windows", "look", "focus", "scroll"})
_NEVER = frozenset({"schedule", "unschedule", "unknown", "save", "drop", "run", "me", "access", "open_shown", "many_files"})

_SOUNDS_LIKE_A_JOB = re.compile(
    r"\b(?:loud(?:er)?|quiet(?:er)?|bright(?:er|ness)?|be up (?:by|at|before)|get me up|dim(?:mer)?|dark(?:er)?|volume|sound|mute|hear|"
    r"(?:music|songs?|tracks?|playlists?|play|pause|skip|remind(?:ers?)?|alarms?|timers?)|wake me|wake up|"
    r"(?:don'?t|do not) (?:let me )?forget|screen\s?shot|picture of|open|launch|close|shut|switch|"
    r"scroll|click|press|type|minimi[sz]e|full\s?screen|windows?|tabs?|browser|chrome|firefox|spotify|youtube|"
    r"google|files?|folders?|documents?|download(?:s|ed)?|pdfs?|projects?|(?:anything|something) set|find|search|look up|look for|"
    r"put on|pull up|bring up|turn (?:it |that |the )?.{0,20}(?:up|down|on|off)|whats\s?app|text|message|tell|"
    r"working on|worked on|cancel|go back|sauti|muziki|nikumbushe|fungua|funga|ongeza|punguza)\b", _I)
_TALKING_ABOUT = re.compile(
    r"^\s*(?:why|who|when did|what (?:do you think|is an?|does|makes)|how (?:do|does|did|come)|"
    r"do you (?:think|like|know)|tell me (?:about|a|why|how|what)|explain|write (?:me )?(?:a|an)|"
    r"should i|is it|are they|i (?:love|like|hate|think|finished|just))\b", _I)
_DIGIT_WORDS = {w: n for n, w in enumerate(
    "zero one two three four five six seven eight nine ten eleven twelve thirteen fourteen fifteen "
    "sixteen seventeen eighteen nineteen".split())}
_DIGIT_WORDS |= {w: 10 * n for n, w in enumerate(
    "twenty thirty forty fifty sixty seventy eighty ninety".split(), 2)}
_DIGIT_WORDS |= {"noon": 12, "midday": 12, "midnight": 12, "half": 30, "quarter": 15}
#: Words a command may add that the user did not say.
_GLUE = frozenset(
    "a an the to of for on in at and or is it that this my me your i am pm about up down please by "
    "remind reminder alarm timer wake set find open search google youtube whatsapp cancel close "
    "today tomorrow tonight morning afternoon evening minute minutes min hour hours second seconds "
    "file files folder with from every day call".split()) - {"call"}


_DENIAL = re.compile(
    r"\b(?:i\s+(?:still\s+)?(?:can(?:'t|not)|am unable|'m unable|don't have (?:access|the ability|a way|memory))|"
    r"i\s+have no (?:access|way))\b", _I)


def denies(reply: str) -> bool:
    """An old "I can't check that". Shown to a model again, it is believed again."""
    return bool(_DENIAL.search(reply.replace("’", "'")))


def told_to_say(reply: str) -> list[str]:
    """Commands a reply tells the user to say. She should do them instead."""
    text = reply.replace("’", "'")
    found = re.findall(r"\b(?:say|saying|try|meant|ask me to)[:,]?\s+[\"'“]([^\"”]{3,120}?)[\"'”](?=[\s.,!?]|$)", text, _I)
    found += re.findall(r"\b(?:just say|you meant|try saying|ask me to)\s+([^\"“”.,!?]{3,120}?)"
                        r"(?=\s+and\s+(?:the|i|it|i'll)\b|[.,!?]|$)", text, _I)
    return list(dict.fromkeys(" ".join(f.split()) for f in found))[:3]


def at_once(step) -> bool:
    """Undone in a second, or only looks."""
    if step.kind == "laptop":           # the drastic ones ask for themselves
        return step.args.get("do") != "close this"
    if step.kind == "screen":
        return step.args.get("do", "") in _SCREEN_AT_ONCE
    return step.kind in _AT_ONCE or step.kind == "url"


def wants_job(reply: str) -> bool:
    """The model says this is a longer piece of work, not a command or a chat."""
    m = re.search(r"\{.*\}", str(reply or ""), re.S)
    try:
        return json.loads(m[0]).get("job") is True if m else False
    except (ValueError, AttributeError):
        return False


#: "Remind me what I said about it" wants telling, not an alarm.
_RECALL = re.compile(r"\W*(?:(?:(?:tiema|elaria)|ok|okay|so|and|please|can\s+you|could\s+you)\W+)*remind\s+me\s+(?:again\s+)?(?:what|who|when|why|how|where|which)\b(?!.*\b(?:at\s+\d|in\s+(?:\d+|an?)\s+(?:min|hour)|tomorrow|tonight))", re.IGNORECASE)


_WORDS_ONLY = re.compile(
    r"\W*(?:(?:(?:tiema|elaria)|ok|okay|so|and|now|please|can\s+you|could\s+you|just|actually)\W+)*(?:"
    r"(?:write|draft|compose|word)\s+(?:(?:me|him|her|them|us)\s+)?(?:an?\s+|the\s+|some\s+)?(?:\w+\s+){0,2}?(?:message|text|reply|apology|caption|tweet|note|birthday\s+wish)\b(?!.*\b(?:send|whatsapp|gmail|file|document|save)\b).*|"
    r"(?:make|keep)\s+(?:it|that)\s+(?:(?:a\s+(?:bit|little|lot)|much|way|even|sound|more|less)\s+)*(?:nicer|kinder|shorter|longer|funnier|softer\s+in\s+tone|simpler|clearer|better|ruder|harsher|politer|polite|formal|casual|friendly|"
    r"serious|funny|short|simple|professional|angry|sweet|romantic))\W*", re.IGNORECASE)


def words_only(text: str) -> bool:
    """Asked for words, or for the last ones changed: the answer itself, no command and no job."""
    return bool(_WORDS_ONLY.fullmatch(str(text or "").strip()))


def sounds_like_a_job(text: str) -> bool:
    """Worth asking for a translation. Plain chat must not pay for one."""
    return (len(text) <= 300 and bool(_SOUNDS_LIKE_A_JOB.search(text))
            and not _TALKING_ABOUT.match(text) and not _RECALL.match(text))


def prompt(text: str, recent: list[tuple[str, str]], *, screen: bool, whatsapp: bool,
           now: str, jobs: bool = False) -> str:
    rows = COMMANDS + (SCREEN_COMMANDS if screen else ()) + (WHATSAPP_COMMANDS if whatsapp else ())
    listed = "\n".join(f"- {forms}   ({about})" for forms, about in rows)
    said = "\n".join(f"{who}: {what[:200]}" for who, what in recent[-4:]) or "(nothing)"
    return (
        "You turn what someone said to their laptop into commands it understands.\n"
        f"Commands, by example:\n{listed}\n\n"
        "Rules:\n"
        "- Use only these forms, changing the details to what was said. One command per job, "
        "at most four, in order.\n"
        "- Copy names, times and message wording from what was said. Never make up a detail.\n"
        "- A complaint can be a request: \"it's too loud\" is \"volume down\".\n"
        "- A question about reminders, volume, files or work is a job too, never conversation.\n"
        "- The words come from speech recognition and may be slightly misheard.\n"
        "- If a needed detail is missing, leave commands empty and put one short question in ask.\n"
        "- If it is conversation, a general question, or a job that is not listed, "
        "leave both empty.\n"
        + ("- If it is real work for an assistant (researching, making a file, finding something in the "
           "browser, choosing something for them to watch or hear, several steps that depend on each other), leave both empty and set job to true.\n"
           if jobs else "")
        + "Answer with JSON only: {\"commands\": [\"...\"], \"ask\": \"\"" + (", \"job\": false" if jobs else "") + "}\n\n"
        f"Now: {now}\nJust before:\n{said}\n\nThey said: {json.dumps(text, ensure_ascii=False)}")


def read(reply: str) -> tuple[list[str], str]:
    """(commands, question) from the model's answer; anything odd is neither."""
    m = re.search(r"\{.*\}", str(reply or ""), re.S)
    try:
        made = json.loads(m[0]) if m else {}
    except ValueError:
        return [], ""
    commands, ask = made.get("commands"), made.get("ask")
    if not isinstance(commands, list) or len(commands) > 4 or not all(
            isinstance(c, str) and 0 < len(c.strip()) <= 200 and "\n" not in c for c in commands):
        return [], ""
    ask = " ".join(ask.split()) if isinstance(ask, str) else ""
    return [c.strip() for c in commands], ask if ask.endswith("?") and len(ask) <= 160 else ""


def _tokens(text: str) -> list[str]:
    return re.findall(r"\d+|[^\W\d_]+", text.casefold().replace("'", "").replace("’", ""))


def made_up(command: str, said: str) -> list[str]:
    """Details in a command that were never said."""
    heard = _tokens(said)
    numbers = {int(t) for t in heard if t.isdigit()} | {_DIGIT_WORDS[t] for t in heard if t in _DIGIT_WORDS}
    numbers |= {a + b for a in numbers for b in numbers if a in range(20, 100, 10) and 0 < b < 10}
    words = set(heard)
    extra = []
    for t in _tokens(command):
        if t.isdigit():
            if int(t) not in numbers and int(t) != 0:
                extra.append(t)
        elif t not in _GLUE and t not in words and not any(
                len(t) > 3 and len(w) > 3 and (t.startswith(w[:-1]) or w.startswith(t[:-1])) for w in words):
            extra.append(t)
    return extra


def check(commands: list[str], said: str, parse) -> tuple[list, bool] | None:
    """(steps, read back first?) when every command is hers and grounded, else None."""
    steps, careful = [], False
    for command in commands:
        made = parse(command)
        if not made or len(made) != 1 or made[0].kind in _NEVER:
            return None
        step = made[0]
        do = step.args.get("do", "")
        # Which app, level or button is visible and undoable; free text is not.
        if step.kind in ("remind", "find", "path", "cancel", "whatsapp", "url", "rename", "move_file", "trash_file") or (
                step.kind == "screen" and do not in _SCREEN_AT_ONCE):
            if made_up(command, said):
                return None
        if step.kind == "whatsapp" and do != "message":
            return None
        if step.kind == "whatsapp" and len(commands) > 1:
            return None                    # its own yes must cover only itself
        if step.kind == "screen":
            careful |= do not in _SCREEN_AT_ONCE
        elif step.kind not in _AT_ONCE and step.kind not in ("whatsapp", "url"):
            careful = True
        steps.append(step)
    return (steps, careful) if steps else None
