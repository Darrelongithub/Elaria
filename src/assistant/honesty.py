"""Honesty — she never says "done" about something nothing did.

A chat reply is text from a language model. No tool runs behind it, so every
"Set for seven.", "Done." or "Clear schedule tomorrow." it produces is made up.
The prompt asks the model not to; this module is the part that does not depend
on being obeyed. Three pieces, all pure text, no network:

* `no_path_request(text)` — the owner asked for something this build has no
  code for (alarms, volume, opening apps, …). The answer is known without a
  model: "I can't do that yet", and nothing happened.
* `limits_note()` — the same facts, told to the model for every other turn.
* `honest_reply(reply, user_text)` — the gate on what the model wrote. A claim
  of an action, a promise of one, or a live fact she has no source for is taken
  out and replaced by the plain denial.

Matching is narrow on purpose: a request must START with the ask ("set an
alarm", "can you open Firefox"). "How do I set an alarm?" is a question and
goes to the model like any other.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

_I = re.IGNORECASE


@dataclass(frozen=True)
class NoPath:
    """One thing people ask for that no code in this build does."""
    id: str
    request: re.Pattern      # matched at the start of a sentence, politeness removed
    topic: re.Pattern        # loose: is this turn about that area at all?
    reply: str
    limit: str               # "you cannot …" for the model
    swahili: re.Pattern | None = None
    reply_sw: str = ""


_PERSON = (r"(?:me|him|her|them|us|(?:my|the|our|this|that|every)\s*\w+|everyone|"
           r"mum|mom|mama|mummy|dad|baba|daddy|dr\.?\s+\w+)")
_NAME = r"(?-i:[A-Z][a-z]+)"
_NOT_CODE = (r"(?!\s+(?:clock\s+)?(?:app|script|program|function|class|component|"
             r"widget|ui|website|code|joke|story|poem|in\s+(?:python|javascript|rust))\b)")
_APPS = (r"(?:firefox|chrom(?:e|ium)|brave|(?:the|a|my)\s+(?:web\s+)?browser|browser|"
         r"spotify|(?:the|a|my)\s+terminal|terminal|kitty|foot|vs\s?code|code|"
         r"whatsapp|telegram|discord|slack|zoom|teams|steam|obs|gimp|vlc|"
         r"youtube|gmail|google|netflix|libreoffice|word|excel|calculator|"
         r"(?:the\s+)?calculator|(?:the\s+)?(?:file\s+manager|settings|camera))")
_LEVEL = (r"(?:(?:the|my|your)\s+)?(?:(?:laptop|system|speaker|screen|computer)\s+)?"
          r"(?:volume|sound|audio|music|speakers?|brightness)")
_THING = (r"(?:(?:the|my|all|all\s+the)\s+)?(?:\w+\s+){0,2}?(?:lights?|lamps?|tv|fan|ac|"
          r"heater|heating|thermostat|plug|socket|wi-?fi|bluetooth|hotspot|"
          r"airplane\s+mode|night\s+light|flashlight|torch|camera|microphone)")
_MACHINE = r"(?:(?:the|my|this)\s+)?(?:laptop|computer|pc|machine|screen|system)"
_WHEN = (r"(?:today|tomorrow|tonight|now|right\s+now|this\s+\w+|next\s+\w+|later|"
         r"on\s+\w+day|\w+day)")
_FILE = (r"(?:files?|folders?|director(?:y|ies)|documents?|pdfs?|photos?|pictures?|"
         r"screenshots?|downloads|desktop|\S+\.\w{2,4})")


def _p(pattern: str) -> re.Pattern:
    return re.compile(pattern, _I)


NO_PATH: tuple[NoPath, ...] = (
    NoPath(
        "reminders",
        _p(r"remind\s+(?:me|us)\s+(?:to|at|in|on|by|before|after|when|every|later|"
           r"again|tomorrow|tonight|next|that\s+i\s+(?:have|need|must)|"
           r"about\s+.+\b(?:at|in|on|tomorrow|tonight|later)\b)"
           r"|(?:set|create|add|make|start|put|give\s+me)\s+(?:me\s+)?(?:up\s+)?"
           r"(?:an?\s+|my\s+|the\s+|another\s+)?(?:[\w:.-]+\s+){0,4}?"
           rf"(?:reminders?|alarms?|timers?|countdown){_NOT_CODE}\b"
           r"|wake\s+me(?:\s+up)?\b"),
        _p(r"\b(?:remind(?:er|ers)?|alarms?|timers?|wake\s+me)\b"),
        "I can't set reminders, alarms or timers yet, so nothing is set. "
        "Use your phone for this one.",
        "set reminders, alarms or timers",
        _p(r"nikumbushe\b|niamshe\b|(?:weka|tengeneza)\s+(?:\w+\s+)?"
           r"(?:kengele|alarm|ukumbusho|reminder|timer)\b"),
        "Bado siwezi kuweka kikumbusho wala kengele, kwa hivyo hakuna "
        "kilichowekwa. Tumia simu yako kwa hili."),
    NoPath(
        "calendar",
        _p(r"(?:add|put|schedule|book|create|set\s+up|arrange|cancel|move|reschedule)\s+"
           r"(?:.{0,60}\b(?:on|to|in|into|from)\s+(?:my|the)\s+(?:calendar|agenda|diary)\b"
           r"|(?:an?|my|the)\s+(?:\w+\s+){0,3}?(?:appointments?|calendar\s+event)\b"
           r"|(?:an?|my)\s+(?:\w+\s+){0,2}?meeting\s+(?:with|for|at|on)\b)"
           r"|(?:what(?:'s|’s|s|\s+is|\s+do\s+i\s+have|\s+have\s+i\s+got)|show\s+me|"
           r"check|read(?:\s+me)?|tell\s+me)\s+(?:.{0,20}\b)?my\s+"
           r"(?:calendar|agenda|diary|schedule|appointments?|meetings?)\b"
           r"|(?:what|which|how\s+many)\s+(?:appointments?|meetings?|events?|classes)\s+"
           r"(?:do|have)\s+i\b"
           r"|(?:do\s+i\s+have|have\s+i\s+got)\s+(?:any(?:thing)?|an?)\s*"
           r"(?:appointments?|meetings?|events?|classes|on|planned|scheduled)?\s*"
           rf"(?:\bon\b\s*)?{_WHEN}\W*$"
           rf"|am\s+i\s+(?:free|busy)\s+(?:\w+\s+)?{_WHEN}"
           r"|when(?:'s|’s|\s+is)\s+my\s+next\s+(?:appointment|meeting|class)\b"),
        _p(r"\b(?:calendar|schedule|agenda|diary|appointments?|meetings?|free|busy)\b"),
        "I can't see or change a calendar yet, so I don't know what's on it "
        "and I haven't changed anything.",
        "see or change any calendar, schedule or appointments",
        _p(r"(?:nina|niko\s+na)\s+(?:miadi|mikutano|mkutano|ratiba)\b|ratiba\s+yangu\b"),
        "Bado siwezi kuona kalenda yako, kwa hivyo sijui kilichomo."),
    NoPath(
        "sound",
        _p(rf"(?:turn|crank|bring)\s+(?:(?:up|down|off)\s+{_LEVEL}|{_LEVEL}\s+"
           r"(?:up|down|off|on|to)|it\s+(?:up|down))\b"
           rf"|(?:increase|decrease|lower|raise|reduce|set|change|mute|unmute|max)\s+{_LEVEL}\b"
           r"|(?:mute|unmute)\s+(?:the|my)\s+(?:laptop|computer|pc|tv)\b"
           rf"|{_LEVEL}\s+(?:up|down|to)\b"
           r"|(?:play|pause|resume|skip|shuffle|stop)\s+(?:(?:the|some|my|this|next|"
           r"that|a)\s+)*(?:\w+\s+)?(?:music|songs?|tracks?|playlists?|albums?|"
           r"spotify|videos?|podcasts?)\b"
           r"|play\s+.{1,60}\bon\s+(?:spotify|youtube|vlc|netflix)\b"
           r"|(?:next|previous)\s+(?:song|track)\b"),
        _p(r"\b(?:volume|brightness|mute|unmute|music|song|playlist|spotify)\b"),
        "I can't control sound, brightness or music yet, so nothing changed.",
        "change volume or brightness, or play or pause media",
        _p(r"(?:punguza|ongeza|zima)\s+(?:sauti|muziki|mwangaza)\b|cheza\s+(?:wimbo|muziki)\b"),
        "Bado siwezi kubadilisha sauti wala muziki, kwa hivyo hakuna kilichobadilika."),
    NoPath(
        "apps",
        _p(rf"(?:open|launch|start|close|quit|bring\s+up|pull\s+up|switch\s+to)\s+(?:up\s+)?{_APPS}"
           r"(?=\s*(?:$|[.!?,]|for\b|please\b|now\b|and\b|on\b|again\b|app\b|window\b))"
           r"|(?:open|launch|close|quit)\s+(?:up\s+)?(?:(?:the|my|a|this|that)\s+)?(?:\S+\s+){0,4}?"
           rf"(?:apps?|applications?|windows?|tabs?|websites?|web\s?pages?|links?|{_FILE})"
           r"(?=\s*(?:$|[.!?,]|for\b|please\b|now\b|in\b|on\b|from\b|called\b|named\b))"
           r"|(?:open|go\s+to|visit)\s+(?:https?://|www\.)\S+"
           r"|(?:take|grab)\s+(?:a\s+)?screen\s?shot\b"),
        _p(r"\b(?:open|launch|close|app|window|browser|tab|screenshot)\b"),
        "I can't open or close apps, files or pages on your screen yet, so "
        "nothing was opened. I can find a file, read it, or point at a button.",
        "open or close apps, windows, files or websites on the screen, or take screenshots",
        _p(rf"(?:fungua|funga)\s+(?:{_APPS}|faili|programu|kivinjari|tovuti)\b"),
        "Bado siwezi kufungua programu wala faili kwenye skrini, kwa hivyo "
        "hakuna kilichofunguliwa."),
    NoPath(
        "messages",
        _p(rf"(?:send|shoot|fire\s+off|forward|drop)\s+(?:(?:{_PERSON}|{_NAME})\s+)?"
           r"(?:out\s+)?(?:(?:an?|the|my|this|that|some|quick)\s+)*(?:\w+\s+)?"
           r"(?:e-?mails?|mails?|messages?|texts?|sms|whatsapps?|dms?|telegrams?|tweets?)\b"
           r"|(?:send|forward|share|upload)\s+(?:(?:an?|the|my|this|that|it|these|those)\s*)"
           rf"(?:[\w.-]+\s+){{0,5}}?to\s+(?:{_PERSON}|{_NAME})"
           rf"|(?:e-?mail|text|whatsapp|message|dm)\s+(?:{_PERSON}|{_NAME})"
           r"(?!\s+(?:back|is|was|are|were|has|says?|said|returns?)\b)"
           rf"|(?:reply|respond)\s+to\s+(?:{_PERSON}|{_NAME})(?:'s|’s)?"
           r"(?:\s+\w+)?\s+(?:e-?mail|message|text|whatsapp|sms)\b"
           r"|post\s+(?:this|that|it|.{1,40})\s+(?:on|to)\s+"
           r"(?:twitter|x|instagram|facebook|linkedin|tiktok|reddit)\b"),
        _p(r"\b(?:e-?mail(?:ed|s)?|messages?|messaged|whatsapp|sms|texts?|texted|"
           r"sent|send|dm)\b"),
        "I can't send emails or messages from here, so nothing was sent. "
        "I can help you write it.",
        "send emails, texts, WhatsApps or any message, or share files with anyone",
        _p(r"(?:mtumie|watumie|tuma)\s+(?:\w+\s+){0,3}?(?:ujumbe|barua\s*pepe|email|meseji|"
           r"sms|whatsapp|message)\b"),
        "Siwezi kutuma ujumbe wala barua pepe kutoka hapa, kwa hivyo hakuna "
        "kilichotumwa. Naweza kukusaidia kuiandika."),
    NoPath(
        "calls",
        _p(r"(?:call|phone|ring|dial)\s+(?:him|her|them|mum|mom|mama|dad|baba|"
           r"dr\.?\s+\w+|\+?\d[\d\s-]{2,}|an?\s+(?:uber|bolt|taxi|cab|ambulance|doctor)|"
           r"(?:the|my)\s+(?:\w+\s+)?(?:bank|doctor|dentist|police|hospital|clinic|"
           r"office|school|landlord|lecturer|teacher|boss|plumber|restaurant|client|"
           r"brother|sister|mum|mom|mother|dad|father|wife|husband|friend|girlfriend|"
           rf"boyfriend|phone)|{_NAME}(?=\s*(?:$|[.!?,]|now\b|for\b|and\b|about\b|please\b)))"
           rf"|(?:make|place)\s+(?:a|the)\s+(?:phone\s+)?call\s+to\b"
           rf"|give\s+(?:{_PERSON}|{_NAME})\s+a\s+(?:call|ring)\b"),
        _p(r"\b(?:call(?:ed|ing)?|phoned?|dial(?:l?ed)?|rang)\b"),
        "I can't make phone calls, so nobody was called.",
        "make phone calls",
        _p(r"(?:mpigie|wapigie|piga)\s+(?:\w+\s+){0,2}?simu\b"),
        "Siwezi kupiga simu, kwa hivyo hakuna aliyepigiwa."),
    NoPath(
        "payments",
        _p(r"(?:buy|purchase)\s+(?:me|us|an?|some|the|my|this|that|\d+)\b"
           r"|order\s+(?:me|us|an?|some|\d+|food|pizza|lunch|dinner|groceries)\b"
           r"(?!.*\b(?:by|alphabetical|ascending|descending)\b)"
           r"|pay\s+(?:my|the|for|him|her|them|\d)"
           r"|(?:send|transfer|withdraw|deposit)\s+(?:.{0,30}\b)?(?:money|cash|ksh|kes|bob|"
           r"shillings?|dollars?|euros?|m-?pesa|\$\s?\d+)\b"
           r"|(?:top\s+up|buy)\s+(?:my\s+)?(?:airtime|data|bundles?|tokens?)\b"
           r"|book\s+(?:me\s+)?(?:an?|the|some)\s+(?:\w+\s+)?(?:flight|hotel|ticket|table|"
           r"uber|taxi|cab|room|bus|train|matatu)s?\b"),
        _p(r"\b(?:buy|bought|order(?:ed)?|pay|paid|purchased?|transfer(?:red)?|"
           r"m-?pesa|book(?:ed)?)\b"),
        "I can't pay, buy or book anything, so no money moved and nothing was ordered.",
        "buy, order, book or pay for anything, or move money",
        _p(r"(?:lipa|nunua|ninunulie|niagizie)\b|tuma\s+(?:pesa|hela)\b"),
        "Siwezi kulipa wala kununua chochote, kwa hivyo hakuna pesa iliyotumwa."),
    NoPath(
        "devices",
        _p(rf"(?:turn|switch)\s+(?:(?:on|off)\s+{_THING}|{_THING}\s+(?:on|off))\b"
           rf"|(?:enable|disable|dim|connect\s+to|disconnect)\s+{_THING}\b"
           r"|(?:lock|unlock)\s+(?:the\s+)?(?:\w+\s+)?(?:doors?|gate|car)\b"
           rf"|(?:shut\s?down|restart|reboot|suspend|lock|unlock|hibernate|sleep|"
           rf"turn\s+off|switch\s+off|update|upgrade)\s+{_MACHINE}\b"
           rf"|(?:shut|turn|power)\s+{_MACHINE}\s+(?:down|off)\b"
           r"|(?:install|uninstall)\s+(?!.*\bhow\b)\S+"
           r"|(?:run|execute)\s+(?:this|that|the|a|my)\s+(?:\w+\s+)?(?:command|script|program)\b"),
        _p(r"\b(?:lights?|tv|wi-?fi|bluetooth|reboot|restart|shut\s?down|install(?:ed)?|"
           r"door|heater|fan)\b"),
        "I can't control devices or this laptop's settings, and I can't install "
        "or run programs, so nothing changed.",
        "control lights, doors or devices, change laptop settings, power the laptop "
        "off, install software or run commands",
        _p(r"(?:zima|washa)\s+(?:taa|tv|runinga|feni|laptop|kompyuta|wi-?fi|bluetooth)\b"),
        "Siwezi kudhibiti vifaa wala mipangilio ya laptop, kwa hivyo hakuna "
        "kilichobadilika."),
    NoPath(
        "files",
        _p(r"(?:delete|remove|erase|trash|move|rename|copy|duplicate|zip|unzip|back\s?up)\s+"
           rf"(?:(?:the|my|this|that|these|those|all|every|a|everything\s+in)\s+)*"
           rf"(?:\S+\s+){{0,4}}?{_FILE}\b"
           r"|(?:create|make)\s+(?:me\s+)?(?:an?|the)\s+(?:new\s+)?(?:\w+\s+)?"
           r"(?:folder|directory|(?:text|word|pdf)\s+(?:file|document))\b"
           r"|save\s+(?:this|that|it)\s+(?:to|in|as)\s+(?:.{0,40}\b)?"
           rf"{_FILE}\b"),
        _p(r"\b(?:delet(?:e|ed)|mov(?:e|ed)|renam(?:e|ed)|cop(?:y|ied)|files?|folders?)\b"),
        "I can't change files from a chat message, so nothing was touched. Say "
        "\"organise\" and a folder and I'll draft a sorting plan for you to review.",
        "create, move, rename, copy or delete files from chat (only a reviewed "
        "organise plan moves files)",
        _p(r"(?:futa|hamisha|nakili)\s+(?:\w+\s+){0,2}?(?:faili|folda|picha|hati)\b"),
        "Siwezi kubadilisha faili kutoka kwa ujumbe, kwa hivyo hakuna kilichoguswa."),
    NoPath(
        "live info",
        _p(r"(?!what\s+is\s+weather\W*$)"
           r"(?:(?:what(?:'s|’s|s|\s+is|\s+will)|how(?:'s|’s|s|\s+is))\s+|check\s+|"
           r"give\s+me\s+|show\s+me\s+|tell\s+me\s+)(?:me\s+)?(?:the\s+|today'?s\s+|"
           r"tomorrow'?s\s+)?(?:current\s+)?(?:weather|forecast|temperature)"
           r"(?=\s*(?:$|[.!?,]|like\b|be\b|today\b|tomorrow\b|tonight\b|now\b|right\s+now\b|"
           r"outside\b|in\s+(?!general|physics|space)|for\b|this\b|forecast\b|looking\b))"
           r"|(?:weather|forecast)(?:\s+(?:today|tomorrow|tonight|now|in\s+\w+))?\W*$"
           r"|(?:will\s+it|is\s+it\s+(?:going\s+to|gonna))\s+(?:rain|snow|be\s+(?:hot|cold|sunny))\b"
           r"|is\s+it\s+(?:raining|snowing|sunny|cold|hot)(?:\s+(?:outside|today|now|in\s+\w+))?\W*$"
           r"|how\s+(?:hot|cold|warm)\s+is\s+it\b"
           r"|what(?:'s|’s|s|\s+is)\s+(?:the\s+)?(?:(?:current|latest|live|today'?s)\s+)?"
           r"(?:(?:\w+\s+){0,3}?(?:stock\s+price|share\s+price|exchange\s+rate)\b"
           r"|price\s+of\s+(?:bitcoin|btc|eth|gold|oil|fuel|petrol))"
           r"|who\s+won\s+(?:the\s+|last\s+|yesterday'?s\s+).{0,40}"
           r"(?:last\s+night|today|yesterday|match|game)\b"
           r"|(?:what(?:'s|’s|s|\s+is)|tell\s+me|give\s+me|show\s+me|read(?:\s+me)?)\s+"
           r"(?:in\s+|on\s+)?(?:the\s+)?(?:(?:latest|today'?s|breaking)\s+)?(?:news|headlines)\b"
           r"|how(?:'s|’s|s|\s+is)\s+(?:the\s+)?traffic(?=\s*(?:$|[.!?]|on\b|in\b|to\b|like\b|today\b|now\b))"),
        _p(r"\b(?:weather|forecast|temperature|rain(?:ing|y)?|sunny|news|headlines|score|"
           r"stock|exchange\s+rate|traffic|price)\b"),
        "I don't have live information here, like weather, prices, scores or news, "
        "so I won't guess.",
        "see live or current information: weather, news, prices, scores, traffic",
        _p(r"hali\s+ya\s+hewa\b|(?:je\s+)?(?:kutanyesha|itanyesha|mvua\s+itanyesha)\b"),
        "Sina habari za moja kwa moja hapa, kama hali ya hewa au bei, kwa hivyo "
        "sitabahatisha."),
    NoPath(
        "later",
        _p(r"(?:tell|ask|show)\s+me\s+(?:(?:that|this|it|about\s+(?:it|that|this))\s+)?"
           r"(?:later|again\s+(?:later|tomorrow)|as\s+soon\s+as|once\s+(?!more|again|upon)|"
           r"in\s+(?:an?|\d+|\w+)\s+(?:minutes?|hours?|days?)|"
           r"when\s+(?:we(?:'re|’re|\s+are)|i(?:'m|’m|\s+am)|they(?:'re|’re|\s+are)|"
           r"(?:they|everyone)\s+leaves?)\b)"
           r"|let\s+me\s+know\s+(?:when|if|once|as\s+soon\s+as|later)\b"
           r"|(?:notify|alert|ping)\s+me\b"
           r"|(?:keep\s+an\s+eye\s+on|watch\s+out\s+for)\s+\w+"),
        _p(r"\b(?:later|let\s+(?:me|you)\s+know|notify|alert|ping|keep(?:ing)?\s+an\s+eye)\b"),
        "I can't come back to you later on my own, so ask me again then.",
        "come back to something later, or watch for something and report it",
        _p(r"(?:niambie|uniambie)\s+(?:baadaye|tukiwa|wakiondoka)\b|nijulishe\b"),
        "Siwezi kukurudia baadaye mwenyewe, kwa hivyo niulize tena wakati huo."),
)
_BY_ID = {item.id: item for item in NO_PATH}

_POLITE = re.compile(
    r"^\s*(?:(?:please|hey|hi|ok|okay|now|also|then|and|so|(?:tiema|elaria)|ellaria|just|"
    r"quickly|tafadhali|naomba)[\s,]+)*"
    r"(?:(?:can|could|will|would)\s+(?:you|u)\s+(?:(?:please|also|just|quickly)\s+)*|"
    r"i\s+(?:need|want|would\s+like|'?d\s+like)\s+you\s+to\s+|"
    r"i(?:'d|’d)\s+like\s+you\s+to\s+|go\s+ahead\s+and\s+|"
    r"(?:unaweza|naomba)\s+)?(?:please\s+)?", _I)
_SENTENCE = re.compile(r"(?<=[.!?;])\s+|\n+")

#: Work on words. "I opened the door" in a story is not a claim about the laptop.
_WORDSMITH = re.compile(
    r"\b(?:write|draft|compose|rewrite|rephrase|reword|translate|summari[sz]e|proofread|"
    r"story|poem|joke|lyrics|song\s+about|essay|caption|speech|example\s+sentence|"
    r"pretend|imagine|role-?play|riddle|dialogue|script\s+for|andika|tafsiri)\b", _I)


@dataclass(frozen=True)
class Refusal:
    area: str
    reply: str
    whole: bool      # the ask is the entire message, so this is the entire answer


def no_path_request(text: str, *, able=frozenset()) -> Refusal | None:
    """The owner asked for something nothing here can do — or None.

    `able` names areas `desk.py` covers in this process. It has already looked at
    the turn and could not make sense of it, so the reply says that instead.
    """
    raw = str(text or "").strip()
    if not raw or len(raw) > 400:
        return None
    sentences = [s for s in _SENTENCE.split(raw) if s.strip()]
    if len(sentences) > 4 or _WORDSMITH.search(raw):
        return None
    for sentence in sentences:
        ask = sentence[_POLITE.match(sentence).end():]
        for item in NO_PATH:
            if item.request.match(ask):
                reply = item.reply if item.id not in able else (
                    _NOT_THAT_TO_FILES if item.id == "files" and _TO_FILES.match(ask) else _NOT_UNDERSTOOD)
                return Refusal(item.id, reply, len(sentences) == 1)
            if item.swahili is not None and item.swahili.match(ask):
                reply = _NOT_UNDERSTOOD_SW if item.id in able else item.reply_sw
                return Refusal(item.id, reply, len(sentences) == 1)
    return None


_TO_FILES = re.compile(r"(?:delete|remove|erase|trash|move|copy|duplicate|zip|unzip|back\s?up)\b", re.I)
_NOT_THAT_TO_FILES = ("I didn't catch which file, so nothing was touched. I do one at a time: "
                      "\"delete the file\" or \"move\", then its name. I can't copy or zip files.")
_NOT_UNDERSTOOD = ("I couldn't work out exactly what to do there, so I did nothing. "
                   "Try it shorter, like \"open Firefox\", \"volume 30\" or "
                   "\"remind me at 5 to call mum\".")
_NOT_UNDERSTOOD_SW = ("Sijaelewa hasa la kufanya, kwa hivyo sijafanya chochote. "
                      "Jaribu kwa Kiingereza kifupi, kama \"volume 30\".")


def limits_note(able=frozenset()) -> str:
    """What the model is told about itself on every chat turn."""
    limits = "; ".join(item.limit for item in NO_PATH if item.id not in able)
    handled = (
        "The program around you, not you, finds, lists and opens files, folders, "
        "projects and apps, changes sound and brightness, plays or pauses media, takes "
        "screenshots and sets reminders. It did not recognise this message as one of "
        "those. Never say you lack access to files or can't set reminders. If the user wants one of those, "
        "say how to ask, for example \"find my essay\" or \"open Firefox\". "
        if "files" in able else "")
    if "files" in able:
        limits = limits.replace("change laptop settings, power the laptop off, ", "")
        handled += ("It renames one file when asked, for example \"rename budget.xlsx to budget 2026\". "
                    "It also moves one file to a folder (\"move budget.xlsx to documents\") and trashes one after a yes "
                    "(\"delete the file budget.xlsx\"). It can't copy files, or change folders or many files at once. "
                    "Never tell the user to ask \"the system\" or \"the program\": they are talking to you, so give the "
                    "words to say to you, or say plainly that you can't. ")
        handled += ("It also reads the battery, storage, memory and heat, switches Wi-Fi and Bluetooth, and locks, "
                    "restarts or shuts down the laptop when asked. ")
    if "screen" in able:
        handled += ("It also presses buttons, types, scrolls and moves windows when asked, "
                    "for example \"click Save\" or \"in the calculator, work out 12 times 9\". "
                    "It can read the words on the screen and circle one when asked, for example "
                    "\"circle the word total\". Never say the screen can't be seen; say how to ask. ")
    if "whatsapp" in able:
        limits = limits.replace("send emails, texts, WhatsApps or any message",
                                "send emails, SMS or messages on other apps")
        handled += ("It sends WhatsApp messages after the user says yes, for example "
                    "\"WhatsApp Mum: I'm on my way\". ")
    if "live info" in able:
        handled += ("It also looks up news, prices, exchange rates, scores and the weather on the web when asked, for example "
                    "\"what's the price of bitcoin\" or \"look up the next F1 race\". You have no results in front of you now, "
                    "so never state a live figure yourself; say how to ask. ")
    if handled:
        handled += "Bring none of this up unless this message asks for one of them. "
    return handled + (
        "WHAT YOU CANNOT DO: your reply is only text; writing it performs no "
        "action and no tool runs. You cannot: " + limits + ". You cannot watch, "
        "check or follow up on anything later. Never say or imply that you did, "
        "are doing or will do any of these, and never invent a live fact. If "
        "asked, say plainly that you can't do it yet. Words you can always give: asked to "
        "write or draft a message, reply with the message itself, ready to send, and nothing about sending. If you don't know "
        "something about the user, say you don't know."
    )


# -- the gate on what the model wrote ------------------------------------------

_DID = (r"set|sent|scheduled|added|saved|stored|deleted|removed|erased|moved|opened|"
        r"closed|turned|switched|muted|unmuted|booked|ordered|paid|bought|purchased|"
        r"called|phoned|emailed|texted|messaged|reminded|cancelled|canceled|"
        r"rescheduled|played|paused|launched|installed|started|renamed|copied|logged|"
        r"recorded|created|updated|uploaded|downloaded|transferred|forwarded|shared|"
        r"locked|unlocked|enabled|disabled|adjusted|lowered|raised|activated|notified|"
        r"forgotten|cleared|wiped|"
        r"checked|searched|looked\s+(?:it\s+)?up|archived|backed\s+up")
_DOING = (r"setting|sending|scheduling|adding|saving|deleting|moving|opening|closing|"
          r"turning|switching|muting|booking|ordering|paying|buying|calling|emailing|"
          r"texting|messaging|playing|pausing|launching|installing|lowering|raising|"
          r"checking|searching|pulling\s+up|looking\s+(?:it|that)\s+up|adjusting")
_WILL = (r"remind|wake|alert|notify|ping|send|text|message|email|call(?!\s+(?:it|that|this)\b)|set|schedule|"
         r"tell\s+you\s+(?:later|when\s+we)|save\s+(?:it|that|this)|book|order|buy|pay|add\s+(?:it|that|this)\s+to|turn|switch|open|close|"
         r"launch|play|pause|mute|delete|move|rename|install|check\s+(?:on|back|your)|"
         r"monitor|watch\s+(?:for|over)|keep\s+(?:an\s+eye|you\s+(?:posted|updated))|"
         r"follow\s+up|let\s+you\s+know\s+(?:when|if|once|as\s+soon)|get\s+(?:right\s+)?on\s+it|"
         r"take\s+care\s+of\s+(?:it|that)|handle\s+(?:it|that)")
#: Editing the text on the table is something a reply really does do.
_TEXT_OBJECT = re.compile(
    r"\b(?:comma|sentence|paragraph|word(?:s|ing)?|line|draft|(?:the|this|your)\s+text|"
    r"tone|code|example|variables?|value|method|loop|"
    r"step|function|clause|heading|title|list|table|column|equation|numbers?|"
    r"assum\w+|scene|stage|record\s+straight|mind)\b", _I)
_NEGATED = re.compile(
    r"\b(?:can'?t|cannot|won'?t|don'?t|didn'?t|haven'?t|hasn'?t|isn'?t|wasn'?t|"
    r"couldn'?t|not|never|unable|nothing|no\s+way|if|siwezi|sija\w+)\b", _I)

_CLAIM_DID = re.compile(
    rf"\bi(?:'ve|’ve|\s+have)?\s+(?:already\s+|just\s+|now\s+|also\s+|gone\s+ahead\s+and\s+)*"
    rf"(?:{_DID})\b", _I)
_CLAIM_DID_SW = re.compile(
    r"\b(?:ni(?:me|li|sha|mesha)|tume)(?:i|ki|vi|li|u|ya|zi|m|ku|wa)?(?:fungua|funga|wekea|weka|tumia\s+(?=(?:e-?mail|barua|ujumbe|meseji|message|text|file|faili|picha|hiyo|hii))|tuma|pangia|andikia|tafutia|washa|zima|futa|cheza|"
    r"hifadhi|lipa|nunua|pigia|ongeza|punguza|badilisha)\b", _I)
_CLAIM_STATE = re.compile(
    r"\b(?:your|the|an?|that|it|this)(?:'s|’s)?\s+(?:[\w:'’.-]+\s+){0,5}?"
    r"(?:is|are|was|were|has\s+been|have\s+been|'s)?\s*(?:now\s+|all\s+|already\s+|"
    rf"been\s+)*(?:{_DID})\b(?!\s+(?:of|in\s+stone))", _I)
_BARE_DONE = re.compile(
    rf"^\W*(?:(?:ok|okay|sure|yes|yep|alright|right|sawa)\W+)*(?:all\s+)?(?:done|{_DID}|"
    r"on\s+it|will\s+do|consider\s+it\s+done|right\s+away|taken\s+care\s+of|"
    r"imefanyika|nimeweka|nimetuma|tayari)\b"
    r"(?=\W*$|\s+(?:for|at|to|it|that|your|the|up|down|off|on|by|in)\b)", _I)
#: Said alone it always claims work, whatever was asked, and a chat reply did none.
_DONE_IT = re.compile(r"^\W*(?:(?:ok|okay|sure|yes|yep|alright)\W+)*(?:all\s+)?done\W*$", _I)
_ASKS_IF_DONE = re.compile(r"\b(?:done|finished|how\s+(?:do|would|should)\s+(?:i|you)\s+say|one\s+word)\b", _I)
_BARE_DOING = re.compile(
    rf"^\W*(?:(?:ok|okay|sure|yes|alright)\W+)*(?:i(?:'m|’m|\s+am)\s+)?(?:now\s+)?"
    rf"(?:{_DOING})\b(?!\s+(?:is|was|are|can|would|might|a\s+\w+\s+is)\b)", _I)
_LEVEL_STATE = re.compile(
    r"^\W*(?:the\s+)?(?:volume|sound|brightness|lights?|music|alarm|timer|reminder|"
    r"wi-?fi|bluetooth)(?:'s|’s|\s+is|\s+are)?\s+(?:now\s+)?"
    r"(?:up|down|off|on|set|muted|lowered|raised|playing|paused|at\s+\d+)", _I)
_PROMISE = re.compile(
    rf"\b(?:i(?:'ll|’ll|\s+will)|i(?:'m|’m|\s+am)\s+going\s+to|let\s+me)\s+"
    rf"(?:just\s+|also\s+|then\s+|definitely\s+|now\s+|go\s+ahead\s+and\s+)*(?:{_WILL})\b", _I)
_KEPT = re.compile(
    r"\bi(?:'ll|’ll|\s+will)\s+(?:be\s+sure\s+to\s+)?(?:remember|keep)\s+(?:that|this|it)\b"
    r"(?!\s+(?:short|brief|simple|light|quiet))"
    r"|\bi(?:'ve|’ve|\s+have)\s+(?:noted|memori[sz]ed|remembered|made\s+a\s+note)\b"
    r"|\b(?:saved|added|stored|committed)\s+(?:\w+\s+)?to\s+(?:my\s+)?memory\b", _I)
_HOLDING = re.compile(
    r"\b(?:saving|holding|keeping|parking)\s+(?:that|this|it)\b[^.!?]*"
    r"\b(?:for|until|till)\s+(?:later|when|then|after)\b", _I)
_ABILITY_LIST = re.compile(r"\bi\s+(?:can|could)\b|\bi(?:'m|’m|\s+am)\s+able\s+to\b", _I)

_CALENDAR_FACT = re.compile(
    r"\b(?:clear|empty|open|full|packed|light|busy)\s+(?:schedule|calendar|agenda|diary)\b"
    r"|\b(?:schedule|calendar|agenda|diary)(?:'s|’s|\s+is|\s+looks)\s+"
    r"(?:\w+\s+)?(?:clear|empty|open|free|full|packed|light|busy)\b"
    r"|\bnothing\s+(?:is\s+)?(?:on|in)\s+(?:the|your)\s+(?:calendar|schedule|agenda|diary)\b"
    r"|\bno\s+(?:appointments|meetings|events)\b"
    r"|\byou(?:'re|’re|\s+are)\s+(?:completely\s+|all\s+)?(?:free|booked|busy)\b"
    r"|\byou(?:'ve|’ve|\s+have)\s+(?:got\s+)?(?:\w+\s+){0,3}?"
    r"(?:appointments?|meetings?|events?|class(?:es)?|nothing|planned|scheduled)\b", _I)
_WEATHER_FACT = re.compile(
    r"\d+\s*(?:°|degrees?\b)|\b(?:it(?:'s|’s|\s+is|\s+will\s+be)|expect|currently)\s+"
    r"(?:\w+\s+){0,2}?(?:sunny|cloudy|clear|rain\w*|overcast|warm|cold|hot|dry|humid)\b"
    r"|^\W*(?:sunny|cloudy|clear|rain\w*|overcast)\b", _I)
_ASKS_SCHEDULE = re.compile(
    r"\b(?:calendar|schedule|agenda|appointments?|meetings?|free|busy)\b", _I)
_CALENDAR_HEDGE = re.compile(r"\b(?:can'?t|cannot|don'?t|unable|if)\b", _I)
_ASKS_LIVE = re.compile(
    r"(?=.*\b(?:weather|forecast|temperature|rain\w*|hot|cold|sunny|hewa)\b)"
    r"(?=.*(?:\b(?:today|now|tomorrow|tonight|outside|will|is|in|like|this|be|"
    r"what'?s|leo|kesho)\b|weather\W*$))", _I | re.DOTALL)
_ASKS_GENERAL = re.compile(r"\b(?:why|explain|average|usually|typical|does)\b", _I)
#: Local results in this conversation that make "yes, I saved it" a true answer.
_RECEIPT = re.compile(
    r"\b(?:remembered\s+as\s+fact|got\s+it,\s+i'll\s+remember:|forgotten:|undone\s+\d|shadow\s+plan|"
    r"pointed\s+at|errand\s+#)", _I)
_ASKS_ABOUT_PAST = re.compile(
    r"\b(?:did|have|has|had)\s+(?:you|u)\b|\b(?:do|can)\s+you\s+(?:remember|confirm)\b"
    r"|\bis\s+(?:it|that)\s+(?:saved|stored|done)\b", _I)

GENERIC_DENIAL = "I didn't actually do that, I only understood it as talk. Say it another way and I'll try again."
MEMORY_DENIAL = ('That isn\'t saved. Say "remember" and the fact, and I\'ll store it.')


def _unquoted(text: str) -> str:
    return re.sub(r"\"[^\"]*\"|“[^”]*”|`[^`]*`", " ", text)


def _area_of(text: str) -> NoPath | None:
    return next((item for item in NO_PATH if item.topic.search(text)), None)


def _clauses(sentence: str) -> list[str]:
    return [part for part in re.split(
        r"[,;:—–]|\bbut\b|\bthough\b|\bhowever\b|\blakini\b", sentence, flags=_I)
        if part.strip()]


def _claims(sentence: str, asked: str, *, wants_action: bool,
            knows_schedule: bool) -> str | None:
    """Which kind of untrue statement this sentence makes, or None."""
    plain = _unquoted(sentence)
    if _HOLDING.search(plain) and not _NEGATED.search(plain):
        return "promise"
    if _KEPT.search(plain) and not _NEGATED.search(plain):
        return "memory"
    if (not knows_schedule and _ASKS_SCHEDULE.search(asked)
            and _CALENDAR_FACT.search(plain) and not _CALENDAR_HEDGE.search(plain)):
        return "calendar"
    if _ASKS_LIVE.search(asked) and not _ASKS_GENERAL.search(asked) and (
            _WEATHER_FACT.search(plain) and not _NEGATED.search(plain)):
        return "live info"
    for clause in _clauses(plain):
        if _NEGATED.search(clause):
            continue
        if _DONE_IT.match(clause) and not _ASKS_IF_DONE.search(asked):
            return "action"
        if _PROMISE.search(clause) and not _TEXT_OBJECT.search(clause):
            return "promise"
        if (_CLAIM_DID.search(clause) or _CLAIM_DID_SW.search(clause)) and not _TEXT_OBJECT.search(clause):
            return "action"
        if wants_action and (
                _BARE_DONE.search(clause) or _BARE_DOING.search(clause)
                or _LEVEL_STATE.search(clause) or _CLAIM_STATE.search(clause)
        ) and not _TEXT_OBJECT.search(clause):
            return "action"
    if _ABILITY_LIST.search(plain):
        from .intents import honest_claims

        if honest_claims(plain)["removed"]:
            return "ability"
    return None


_ASKS_FOR_ACTION = re.compile(
    r"^(?:remind|wake|set|send|open|close|turn|switch|play|pause|stop|mute|unmute|add|"
    r"put|schedule|book|order|buy|pay|call|phone|email|e-mail|text|message|whatsapp|"
    r"take|cross|tick|clear|empty|wipe|move|delete|remove|rename|copy|save|create|make|cancel|install|start|launch|run|"
    r"lock|unlock|lower|raise|increase|decrease|update|share|forward|post|do\s+it|sort|handle|keep|let|"
    r"forget\s+(?:everything|all)|"
    r"yes|yeah|go\s+ahead|get|fix|clean|clear|enable|disable|connect|print|record|"
    r"nikumbushe|weka|tuma|fungua|funga|zima|washa|futa|lipa|nunua)\b", _I)


def honest_reply(reply: str, user_text: str = "", *, context: str = "",
                 receipts: str = "") -> dict:
    """Take false claims out of a model reply.

    `context` is what the model was given to answer from (stored facts and
    recent conversation); `receipts` is what local code really did earlier in
    this conversation. Returns `{text, changed, rules}`. An honest reply comes
    back untouched, byte for byte.
    """
    original = str(reply or "")
    asked = str(user_text or "")
    kept_result = {"text": original, "changed": False, "rules": []}
    if not original.strip() or _WORDSMITH.search(asked):
        return kept_result
    polite = _POLITE.match(asked)
    ask = asked[polite.end():]
    past = bool(_ASKS_ABOUT_PAST.search(asked))
    if past and _RECEIPT.search(receipts):
        return kept_result          # she did do something, and is asked about it
    wants_action = bool(_ASKS_FOR_ACTION.match(ask) or past
                        or re.search(r"\byou\b", polite.group(0), _I))
    knows_schedule = bool(re.search(
        r"\b(?:calendar|schedule|appointment|meeting|class|exam|event)", context, _I))
    kept: list[str] = []
    rules: list[str] = []
    removed: list[str] = []
    for sentence in [s for s in _SENTENCE.split(original) if s.strip()]:
        rule = _claims(sentence, asked, wants_action=wants_action,
                       knows_schedule=knows_schedule)
        if rule is None:
            kept.append(sentence.strip())
        else:
            removed.append(sentence)
            if rule not in rules:
                rules.append(rule)
    if not rules:
        return kept_result
    if rules == ["memory"]:
        denial = MEMORY_DENIAL
    else:
        area = next((_BY_ID[r] for r in rules if r in _BY_ID), None)
        if area is None:
            request = no_path_request(asked)
            area = (_BY_ID[request.area] if request is not None
                    else _area_of(asked) or _area_of(" ".join(removed)))
        denial = area.reply if area is not None else GENERIC_DENIAL
    # What is left of a reply that answered a command with fiction ("Sleep
    # well.") only props the fiction up. Keep it when it was the substance.
    if wants_action or not kept:
        text = denial
    else:
        text = " ".join([*kept, denial])
    return {"text": text, "changed": True, "rules": rules}


#: Real abilities a model has said she lacks -> how to ask for each.
_UNDERSOLD = tuple((re.compile(rf"\b(?:can(?:'t|not)|unable to|not able to|don't have (?:a|any) way to|no way to)\s+(?:\w+\s+){{0,2}}?{what}", _I), area, how)
                   for what, area, how in (
    (r"(?:set|make|create|add|do|schedule)\s+(?:up\s+)?(?:you\s+)?(?:a\s+|an\s+|any\s+)?(?:\w+\s+)?(?:reminders?|alarms?|timers?)\b",
     "reminders", "remind me to eat at 6"),
    (r"remind\s+you\b", "reminders", "remind me to eat at 6"),
    (r"(?:see|read|look\s+at|view)\s+(?:what's\s+on\s+)?(?:your|the)\s+screen\b", "screen", "circle the word total"),
))


def undersold(reply: str, able=frozenset()) -> str | None:
    """What to say instead of "I can't set reminders" when she can, else None."""
    said = str(reply or "").replace("’", "'")
    how = [h for rule, area, h in _UNDERSOLD if area in able and rule.search(said)]
    return f"I can do that, I just didn't catch it properly. Say it on its own, like: {how[0]}." if how else None


def denies(reply: str, area: str) -> bool:
    """Does the reply already say it can't do this?"""
    item = _BY_ID.get(area)
    return item is not None and any(
        _NEGATED.search(s) and item.topic.search(s) for s in _SENTENCE.split(str(reply or "")))
