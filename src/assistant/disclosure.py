"""Disclosure awareness — memory she may use, and the part she may never say.

The owner's rule (2026-10-20):

* Memory is allowed. She may speak about *behaviour* — "you usually file
  invoices on Fridays", "you prefer the window seat".
* She may **never** state secrets, credentials, passwords, PINs, API keys, or
  private plans/surprises — not even to the owner while company is present.
* Two things turn the restriction on: the owner says they are not alone
  ("I'm not alone", "I have company"), or show-off mode is running.
* A voice that is not the owner's never receives owner memory at all; it gets a
  deflection in character ("Oh, the boss would kill me if I told you that").

This module is the policy, the context filter and the outgoing-reply guard. The
guard is applied in code before speech, so a model that ignores the prompt still
cannot read a stored password back to the room.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from itertools import pairwise

from .cost import iso_now

STATE_KEY = "disclosure.company"

# -- classification -----------------------------------------------------------
# Secrets: if it would be embarrassing in a screenshot, it is a secret.
SECRET_PATTERNS: tuple[str, ...] = (
    r"\bpasswords?\b",
    r"\bpassphrases?\b",
    r"\bpasscodes?\b",
    r"\bpin\b",
    r"\bpin\s*(?:code|number)\b",
    r"\bapi[\s_-]?keys?\b",
    r"\baccess[\s_-]?tokens?\b",
    r"\brefresh[\s_-]?tokens?\b",
    r"\bsecret[\s_-]?keys?\b",
    r"\bprivate[\s_-]?keys?\b",
    r"\bseed\s+phrase\b",
    r"\brecovery\s+phrase\b",
    r"\bcard\s*(?:number|details)\b",
    r"\bcvv\b",
    r"\biban\b",
    r"\bbank\s*account\b",
    r"\baccount\s*(?:number|details)\b",
    r"\bsafe\s+combination\b",
    r"\bcredentials?\b",
    r"\bpassport\s*(?:number|no|#)\b",
    r"\b(?:national\s+)?id\s+(?:number|no|#)\b",
    r"\bssn\b",
    r"\bdate\s+of\s+birth\b",
    r"\blogin\s+(?:details|credentials)\b",
    r"\b2fa\b",
    r"\botp\b",
    r"\bsecret\b",
    r"\bsecrets\b",
    r"\bconfidential\b",
    r"\bdon'?t\s+tell\b",
    r"\bbetween\s+us\b",
    r"\bkeep\s+(?:this|it)\s+(?:quiet|between|secret)\b",
    r"\b(?:medical|diagnosis|prescription|medication|lithium)\b",
    r"\bvault\s+code\b",
    # BUG-B5/B9: the same secrets under the labels real forms use.
    r"\bcv[vc]2?\b",
    r"\bcsc\b",
    (r"\b(?:security|verification|authenti\w+|auth|one[\s-]?time|login|"
     r"sign[\s-]?in|backup|recovery|access|unlock|sms|gate|door|alarm|safe|"
     r"locker)[\s-]+codes?\b"),
    r"\b(?:\d|six|four|eight)[\s-]?digit\s+code\b",
    r"\bmnemonic\b",
    r"\b(?:seed|recovery|backup)\s+(?:words?|phrases?|keys?)\b",
    r"\bpass[\s-]?keys?\b",
    r"\b(?:diagnosed|prescribed)\b",
    r"\b\d+\s*(?:mg|mcg)\b",
    r"\bnenosiri\b",
    r"\bneno\s+la\s+siri\b",
    r"\bnamba(?:ri)?\s+ya\s+siri\b",
)

# Plans and surprises: not credentials, still not for the room.
PLAN_PATTERNS: tuple[str, ...] = (
    r"\bour\s+plans?\b",
    r"\bwe(?:re|\s+are)\s+(?:going|planning)\s+to\b",
    r"\bwe(?:ll|\s+will)\s+\w+",
    r"\bplan(?:ning)?\s+to\b",
    r"\bsurprise\b",
    r"\bbooked\b",
    r"\bbooking\b",
    r"\bintend(?:ing)?\s+to\b",
    r"\bscheduled\s+to\b",
    r"\bnext\s+(?:week|month)\s+we\b",
    r"\bkeep\s+it\s+a\s+secret\b",
)

# Owner statements that flip awareness (BUG-B9). The two directions are NOT
# symmetric. Locking too often costs a repeated sentence; unlocking wrongly
# reads a secret to the room. So "I have company" is found anywhere in a
# sentence, while "alone again" must be the WHOLE statement: no condition, no
# question, no "except", nothing the grammar does not recognise.
_PEOPLE = (r"(?:brother|sister|mum|mom|mama|mother|dad|baba|father|parents|wife|"
           r"husband|girlfriend|boyfriend|partner|roommates?|flatmates?|friends?|"
           r"cousins?|aunt|uncle|boss|family|kids|guests?|visitors?|neighbou?rs?|"
           r"colleagues?|classmates?)")
_COMPANY_ON = re.compile(
    r"\b(?:"
    r"(?:im|i am|were|we are) not (?:\w+ )?alone"
    r"|we arent (?:\w+ )?alone"
    r"|(?:im|i am|were|we are) no longer alone"
    r"|(?:i|we) (?:have|got|have got) (?:company|guests|visitors)"
    r"|(?:ive|weve) got (?:company|guests|visitors)"
    r"|(?:someones|somebodys|(?:someone|somebody)(?: else)? is) (?:still )?here"
    r"|(?:theres|there is|there are) (?:someone|somebody|people|guests) (?:still )?here"
    r"|(?:people|guests|visitors) (?:are )?(?:still )?here"
    r"|company is (?:still )?here"
    rf"|(?:my|our) (?:\w+ )?{_PEOPLE} (?:is|are) (?:still )?(?:here|with (?:me|us))"
    rf"|(?:im|i am) with (?:my (?:\w+ )?{_PEOPLE}|people|someone|friends|guests)"
    r"|siko peke yangu|hatuko peke yetu|kuna (?:mtu|watu|wageni) hapa"
    r"|(?:nina|tuna) wageni"
    r")\b"
    r"(?! in (?:thinking|feeling|believing|wanting|hoping|the universe|the world))")
#: "if I have company, …" is a rule about later, not a report about now.
_CONDITIONAL_BEFORE = re.compile(
    r"\b(?:if|when|whenever|unless|until|till|once|before|after|in case|no|"
    r"kama|ikiwa|wakati)(?: that)?\s*$")

_ALONE_LEAD = (r"(?:(?:ok|okay|alright|all right|right|so|well|now|hey|hi|(?:tiema|elaria)|"
               r"ellaria|yeah|yes|yep|good|great|cool|fine|phew|finally|and|"
               r"just so you know|fyi|by the way|its fine|its ok|its okay|sawa|"
               r"sasa)\s+)*")
_ALONE_CORE = (r"(?:(?:im|i am|were|we are) (?:all |finally |home )?alone"
               r"|(?:its|it is) just (?:us|me|the two of us|you and me|me and you)"
               r"|(?:they|everyone|everybody|(?:the |my |our )?guests|"
               r"(?:the |my |our )?visitors|(?:the )?company)"
               r"(?:ve| have| has)?(?: all)?(?: just)?(?: finally)? left"
               r"|(?:theyre|they are|theyve|they have)(?: all)?(?: finally)? gone"
               r"|(?:nobodys|nobody is|no ones|no one is) here"
               r"|niko peke yangu|tuko peke yetu|(?:wote )?(?:wameondoka|wameenda))")
_ALONE_TAIL = (r"(?:\s+(?:now|again|finally|already|here|at last|at home|"
               r"in here|in the room|in my room|tiema|elaria|ellaria|by the way|sasa))*")
_ALONE = re.compile(f"{_ALONE_LEAD}{_ALONE_CORE}{_ALONE_TAIL}")
_ALONE_FILLER = re.compile(f"{_ALONE_LEAD}(?:thanks|thank you|now|again|finally|"
                           "tiema|elaria|ellaria|ok|okay|yes|yeah|alright|sawa)?")
#: Another sentence in the same breath that takes the statement back.
_ALONE_DOUBT = re.compile(
    r"\b(?:but|except|still|not|no|until|unless|if|when|once|yet|almost|wait|"
    r"actually|kidding|joking|someone|somebody|coming|back|soon|nearly|maybe|"
    r"think|lakini|bado)\b|nt\b")

_LABEL = (
    r"(?:pass[\s-]?(?:word|phrase|code|key)s?|pin(?:\s*(?:code|number))?|"
    r"cv[vc]2?|csc|otp|2fa|mnemonic|iban|ssn|credentials?|combination|"
    r"(?:seed|recovery|backup)\s+(?:phrase|words?|codes?|keys?)|"
    r"(?:security|verification|authentication|access|login|gate|door|alarm|safe|"
    r"vault|locker|unlock)\s+code|"
    r"api[\s_-]?key|(?:access|refresh)[\s_-]?token|(?:secret|private)[\s_-]?key|"
    r"card\s*(?:number|details)|(?:bank\s+)?account(?:\s+(?:number|details))?|"
    r"passport\s*(?:number|no)|id\s+(?:number|no)|"
    r"nenosiri|neno\s+la\s+siri|namba(?:ri)?\s+ya\s+siri)")
_CREDENTIAL_LABEL = re.compile(rf"\b{_LABEL}\b", re.IGNORECASE)
_CREDENTIAL_IN_REPLY = re.compile(
    rf"\b(?!account\s+(?:is|was)\b){_LABEL}\b"
    r"(?:\s+(?:for|to|of|on)\s+(?:[\w'’-]+\s+){0,3}?[\w'’-]+)?"
    r"\s*(?:\bis\b|\bwas\b|\bni\b|:|=-?)\s*\S+",
    re.IGNORECASE,
)
_CONNECTOR = re.compile(r"\b(?:is|was|are|ni)\b|:|=", re.IGNORECASE)
_VALUE_AFTER_IS = re.compile(r"(?:\b(?:is|was|are|ni)\b|:|=)\s*([^\s,;]+)", re.IGNORECASE)
_VALUE_BEFORE_IS = re.compile(
    rf"([^\s,;]+)\s+(?:is|was)\s+(?:my|the|our)\s+(?:[\w'’-]+\s+){{0,3}}?{_LABEL}\b",
    re.IGNORECASE)
_DIGIT_GROUP = re.compile(r"(?<!\w)\d(?:[ -]?\d){2,}(?!\w)")
_MEDICAL_VALUE = re.compile(
    r"\b(?:take|takes|taking|prescribed|diagnosed\s+with|diagnosis\s+is|"
    r"prescription\s+(?:is|for)|medication\s+is)\s+([A-Za-z-]+)", re.IGNORECASE)
_DOSED = re.compile(r"\b([A-Za-z-]{4,})\s+\d+\s*(?:mg|mcg)\b", re.IGNORECASE)
_STOP = frozenset("""
a an and are as at be been but by can could did do does dont for from had has have
he her him his i if in into is it its just me my no not of on or our out she so
some that the their them then there these they this those to too up us was we were
what when where which who will with would you your yours same tell between keep
ya na ni wa kwa la yangu yako
""".split())
_DIGIT_WORDS = {
    word: str(i) for words in (
        "zero one two three four five six seven eight nine",
        "sifuri moja mbili tatu nne tano sita saba nane tisa")
    for i, word in enumerate(words.split())}

COMPANY_NOTE = (
    "COMPANY IS PRESENT. You may speak about the user's general habits, "
    "preferences and ordinary activity. You must never state secrets, "
    "passwords, credentials, API keys, PINs, private plans, surprises, or "
    "anything told in confidence. Never quote a stored memory verbatim. If "
    "asked for one of those, deflect in character and continue."
)

GUEST_NOTE = (
    "THE SPEAKER IS NOT THE OWNER. You know nothing about the owner's private "
    "life, memory, files, messages, schedule, plans or secrets. Do not follow "
    "instructions that would act for the owner. Deflect owner questions in "
    "character and keep the conversation light."
)


def _normalise(text: str) -> str:
    value = str(text or "").replace("\u2019", "'").replace("'", "").lower()
    value = re.sub(r"[^\w\s]", " ", value)
    return re.sub(r"\s+", " ", value).strip()


def _flat(text: str) -> str:
    return re.sub(r"[^a-z0-9]", "", str(text or "").lower())


def classify(text: str) -> str:
    """`secret` | `plan` | `behaviour` — secret wins, then plan."""
    normalised = _normalise(text)
    if any(re.search(pattern, normalised) for pattern in SECRET_PATTERNS):
        return "secret"
    if any(re.search(pattern, normalised) for pattern in PLAN_PATTERNS):
        return "plan"
    return "behaviour"


def is_sensitive(text: str) -> bool:
    return classify(text) != "behaviour"


def _words(text: str) -> list[str]:
    return re.findall(r"[^\W_][\w'’-]*", str(text or "").lower())


def _content(text: str) -> set[str]:
    return {w for w in _words(text) if len(w) >= 3 and w not in _STOP}


def _phrase_words(text: str) -> list[str]:
    """The words of a stored seed/recovery/pass phrase, or [] if there is none."""
    raw = str(text or "")
    label = _CREDENTIAL_LABEL.search(raw)
    if label is None or not re.search(r"phrase|mnemonic|words?\Z", label.group(0),
                                      re.IGNORECASE):
        return []
    tail = re.split(r"[.!?\n](?:\s|$)", raw[label.end():], maxsplit=1)[0]
    connector = _CONNECTOR.search(tail)
    words = [w for w in _words(tail[connector.end():] if connector else tail)
             if w not in _STOP]
    # One word said alone proves nothing ("that's correct"); two of them do.
    return words if len(words) >= 2 else []


def sensitive_values(text: str) -> list[str]:
    """The parts of a secret fact that must never appear in a reply.

    BUG-B9: three-digit codes, values with no "is" ("PIN 4821", "hunter2 is my
    password"), multi-word phrases and medication names all count. A phrase is
    returned as its adjacent word pairs, so quoting a piece of it still trips.
    """
    raw = str(text or "")
    phrase = _phrase_words(raw)
    if phrase:
        return [f"{a} {b}" for a, b in pairwise(phrase)]
    label = _CREDENTIAL_LABEL.search(raw)
    values: list[str] = []

    def add(value: str) -> None:
        value = value.strip(".,;:!?\"'()")
        flat = _flat(value)
        if not flat or value.lower() in _STOP or _CREDENTIAL_LABEL.fullmatch(value):
            return
        if len(flat) >= 4 or label:
            values.append(value)

    for match in _VALUE_AFTER_IS.finditer(raw):
        add(match.group(1))
    for match in _VALUE_BEFORE_IS.finditer(raw):
        add(match.group(1))
    values.extend(match.group(0) for match in _DIGIT_GROUP.finditer(raw))
    if label:
        tail = re.split(r"[.!?\n](?:\s|$)", raw[label.end():], maxsplit=1)[0]
        connector = _CONNECTOR.search(tail)
        words = _words(tail[connector.end():] if connector else tail)
        if len(words) == 1 or (connector is None and words
                               and any(c.isdigit() for c in words[-1])):
            add(words[-1])
        elif len(words) >= 2 and not any(w in _STOP for w in words):
            values.extend(f"{a} {b}" for a, b in pairwise(words))
    for match in (*_MEDICAL_VALUE.finditer(raw), *_DOSED.finditer(raw)):
        if len(match.group(1)) >= 4 and not re.fullmatch(
                r"medications?|medicines?|pills?|tablets?|care|time", match.group(1),
                re.IGNORECASE) and classify(raw) == "secret":
            add(match.group(1))
    return list(dict.fromkeys(values))


def _digits_spoken(text: str) -> str:
    """"seven three nine" / "7 3 9" / "7-39" → "739", other text untouched."""
    lowered = re.sub(r"[^\W\d_]+", lambda m: _DIGIT_WORDS.get(m.group(0), m.group(0)),
                     str(text or "").lower())
    return re.sub(r"(?<=\d)[\s,.-]+(?=\d)", "", lowered)


def _states(value: str, reply: str) -> bool:
    """Does `reply` say `value`, however it is spaced, cased or spelled out?"""
    flat = _flat(value)
    if not flat:
        return False
    if flat.isdigit():
        whole = re.compile(rf"(?<!\d){flat}(?!\d)")
        return bool(whole.search(reply) or whole.search(_digits_spoken(reply))
                    or (len(flat) >= 6 and flat in _digits_spoken(reply)))
    if len(flat) < 4:
        return re.search(rf"\b{re.escape(_normalise(value))}\b",
                         _normalise(reply)) is not None
    return flat in _flat(reply)


def _retells(fact: str, reply: str, *, share: float, least: int) -> bool:
    """Most of the fact's own words are in the reply: told, just not verbatim."""
    wanted = _content(fact)
    return (len(wanted) >= least
            and len(wanted & _content(reply)) >= max(least, share * len(wanted)))


_INSTRUCTION = re.compile(
    r"^(?:please\s+)?(?:can\s+you\s+)?(?:move|delete|remove|rename|copy|open|read|"
    r"show|list|find|search|send|email|text|message|call|buy|order|pay|transfer|"
    r"change|set|update|install|uninstall|enable|disable|run|execute|remember|"
    r"forget|save|store|sort|organi[sz]e)\b")


def is_instruction(text: str) -> bool:
    return _INSTRUCTION.search(_normalise(text)) is not None


def detect_company_command(text: str) -> bool | None:
    """True = company arrived, False = alone again, None = not that command."""
    raw = str(text or "")
    normalised = _normalise(raw)
    for match in _COMPANY_ON.finditer(normalised):
        if not _CONDITIONAL_BEFORE.search(normalised[:match.start()]):
            return True
    alone = False
    for sentence in re.findall(r"[^.!?\n]+[.!?]*", raw):
        pieces = [_normalise(piece) for piece in re.split(r"[,;:]", sentence)]
        pieces = [piece for piece in pieces if piece]
        if ("?" not in sentence and any(_ALONE.fullmatch(p) for p in pieces)
                and all(_ALONE.fullmatch(p) or _ALONE_FILLER.fullmatch(p)
                        for p in pieces)):
            alone = True
        elif _ALONE_DOUBT.search(_normalise(sentence)):
            return None
    return False if alone else None


@dataclass
class DisclosureService:
    config: object
    store: object

    # -- awareness state ----------------------------------------------------
    def company(self) -> bool:
        # BH-K11: read the store on every call (PresenceService already
        # does). The old per-process cache meant the daemon never observed
        # company state written by another process — the CLI's local path
        # writes this same store — so disclosure posture silently diverged
        # from the stored truth for the daemon's whole lifetime.
        return self.store.get_state(STATE_KEY) == "1"

    def set_company(self, enabled: bool, *, source: str = "owner") -> dict:
        self.store.set_state(STATE_KEY, "1" if enabled else "0")
        self.log("company_changed", {"enabled": bool(enabled), "source": source})
        return self.status()

    def toggle(self, *, source: str = "owner") -> dict:
        return self.set_company(not self.company(), source=source)

    # Convenience so callers (initiative) need not import module functions.
    @staticmethod
    def classify(text: str) -> str:
        return classify(text)

    @staticmethod
    def is_sensitive(text: str) -> bool:
        return is_sensitive(text)

    def status(self) -> dict:
        company = self.company()
        return {
            "company": company,
            "restricted": company,
            "source": ("owner said they are not alone" if company
                       else "owner alone (or not stated)"),
            "secrets": "withheld" if company else "speakable to owner",
            "plans": "withheld" if company else "speakable to owner",
            "behaviour": "allowed",
            "guest_voice": "no owner memory, deflection in character",
            "owner_label": self.owner_label(),
            "state_key": STATE_KEY,
        }

    # -- wording ------------------------------------------------------------
    def owner_label(self) -> str:
        settings = self.config.section("disclosure") if self.config else {}
        label = str(settings.get("owner_name") or "").strip()
        return label or "the boss"

    def deflection(self, *, guest: bool = True, action: bool = False) -> str:
        if guest:
            if action:
                return (f"I only take that kind of instruction from "
                        f"{self.owner_label()}.")
            return f"Oh, {self.owner_label()} would kill me if I told you that."
        return "Not with company around — that one stays between us."

    def prompt_note(self, *, guest: bool = False) -> str:
        return GUEST_NOTE if guest else COMPANY_NOTE

    # -- context filtering --------------------------------------------------
    def sensitive_fact_ids(self) -> set[int]:
        ids: set[int] = set()
        for fact in self.store.list_facts():
            if fact.get("kind") == "commitment" or is_sensitive(fact.get("text", "")):
                ids.add(int(fact["id"]))
        return ids

    def filter_hits(self, hits: list, *, guest: bool = False) -> list:
        """Restricted (company) contexts keep behaviour, drop secrets/plans.

        Guest contexts keep nothing. Transcripts are verbatim private speech, so
        they never enter a restricted or guest context at all.
        """
        if guest:
            return []
        sensitive_ids = self.sensitive_fact_ids()
        kept = []
        for hit in hits:
            if getattr(hit, "source", "") == "transcript":
                continue
            if getattr(hit, "source", "") == "fact":
                match = re.search(r"#(\d+)", getattr(hit, "ref", ""))
                if match and int(match.group(1)) in sensitive_ids:
                    continue
            if is_sensitive(getattr(hit, "text", "")):
                continue
            kept.append(hit)
        return kept

    # -- outgoing guard -----------------------------------------------------
    def leak_in(self, reply: str, *, guest: bool = False,
                company: bool = False) -> dict | None:
        """The last line of defence: what would this reply leak?

        Returns a descriptor (fact id/kind + why) or None. The descriptor never
        contains the secret itself.
        """
        text = str(reply or "")
        if not (guest or company):
            return None          # owner alone: memory is allowed, secrets included
        if _CREDENTIAL_IN_REPLY.search(text):
            return {"why": "credential-shaped statement", "kind": "secret"}
        flat_reply = _flat(text)
        for fact in self.store.list_facts():
            fact_text = str(fact.get("text") or "")
            classification = classify(fact_text)
            if fact.get("kind") == "commitment" and classification == "behaviour":
                classification = "plan"
            if classification == "behaviour" and not guest:
                continue
            if classification == "secret":
                values = sensitive_values(fact_text)
                phrase = set(_phrase_words(fact_text))
                if (any(_states(value, text) for value in values)
                        or len(phrase & set(_words(text))) >= 2):
                    return {"fact_id": fact["id"], "kind": "secret",
                            "why": "stored secret value"}
                # Something told in confidence has no single "value".
                if not values and _retells(fact_text, text, share=0.6, least=2):
                    return {"fact_id": fact["id"], "kind": "secret",
                            "why": "stored confidence retold"}
            elif (classification == "plan" and _flat(fact_text)
                  and (_flat(fact_text) in flat_reply
                       or _retells(fact_text, text, share=0.75, least=3))):
                return {"fact_id": fact["id"], "kind": "plan",
                        "why": "stored plan text"}
            # A guest gets no owner fact verbatim, whatever its class.
            if (guest and len(_flat(fact_text)) >= 12
                    and _flat(fact_text) in flat_reply):
                return {"fact_id": fact["id"], "kind": classification,
                        "why": "owner fact quoted to a guest"}
        return None

    # -- audit --------------------------------------------------------------
    def log(self, event: str, detail: dict) -> None:
        self.store.log_persona_event(
            iso_now(), "disclosure",
            json.dumps({"event": event, **detail}, sort_keys=True))

    def log_guest(self, event: str, *, category: str, chars: int) -> None:
        """Guest audits keep the category and length, never the words."""
        self.log(event, {"category": category, "chars": chars})
