"""No support person is available: ask the caller for a time and a contact (#2909).

    agent:  OFFER                          caller: "Yes, please."
    agent:  TIME                           caller: "Tomorrow."
    agent:  TIME_OF_DAY                    caller: "At three in the afternoon."
    agent:  CONTACT                        caller: "415 555 2671."
    agent:  "I have this phone number: 4 1 5, 5 5 5, 2 6 7 1. Is that correct?"
    agent:  SENT

Fixed texts and rules, no LLM. The time stays in the caller's own words. After words that are
no answer, Gemma answers, and then the open question comes again, two times at most. An answer
with other words in it goes through the plan first (main.py): an emergency closes the dialog.
The contact is never in a log line.
"""

from __future__ import annotations

import asyncio
import enum
import logging
import re
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from functools import partial
from typing import Any, NamedTuple

import httpx
from livekit.agents import llm
from ulid import ULID

logger = logging.getLogger("support-agent.appointment")

# --- the texts ---------------------------------------------------------------

OFFER = (
    "No support person is available right now. We can schedule one for a time that you prefer. "
    "Do you want that?"
)
OFFER_AGAIN = "Do you want to schedule a support person for another time?"
TIME = "What day and time do you prefer?"
TIME_OF_DAY = "At what time?"
DAY = "On which day?"
CONTACT = "What phone number or email address can we use to reach you?"
CONTACT_AGAIN = "Please say the whole phone number or email address again."
NO_NUMBER_HERE = "I cannot see your phone number in this call. Please say it, or say an email address."
ANY_TIME = "Is any time okay for you?"
HELP = "What do you need help with?"
TAKE_TIME = "Okay, take your time."
WAIT = "One moment, I send your request."
SENT = "Thank you. I sent your request to our support team. They will contact you to confirm the time."
FAILED = "I am sorry, I could not send your request. You can ask for a person again later."
TOO_MANY = "I already sent three requests in this call, so I cannot send one more."
CANCELLED = "Okay, no appointment. What else can I help you with?"
NO_CONTACT = (
    "Without a phone number or an email address, our team cannot reach you. So I did not send a "
    "request. What else can I help you with?"
)
NOT_SENT = "I did not send a request to our support team. To schedule a person, ask for a person again."
# Before the open question.
WHY = "Our support team needs it to contact you."
HOW_LONG = "Our support team will contact you to confirm the time. I do not know how long it takes."
NEW_TIME = "Okay, I wrote down the time."
NOT_CONFIRMED = " (not confirmed by the caller)"
_TEXTS = frozenset({
    OFFER, OFFER_AGAIN, TIME, TIME_OF_DAY, DAY, ANY_TIME, CONTACT, CONTACT_AGAIN, NO_NUMBER_HERE, HELP, TAKE_TIME,
    WAIT, SENT, FAILED, TOO_MANY, CANCELLED, NO_CONTACT, NOT_SENT,
})  # fmt: skip
_ENDS = (FAILED, TOO_MANY, CANCELLED, NO_CONTACT, NOT_SENT)
_READ_BACK = re.compile(
    r"I have this (?:phone number|email address): .+\. Is that correct\?|I have .+ so far\. Please say the rest\."
)


def is_own_text(text: str) -> bool:
    for before in (WHY, HOW_LONG, NEW_TIME):
        text = text.removeprefix(f"{before} ")
    return text in _TEXTS or _READ_BACK.fullmatch(text) is not None


_TEAM_DOES = (
    "You cannot change, cancel, confirm or add a note to the request, and you do not know when they call. "
    "The support team will contact the caller, and the caller can tell them"
)
_OPEN_RULE = (
    "The caller is making a request for an appointment with the support team. Answer only their last words, "
    "in one or two short sentences. The system makes the request and asks for the time and the contact "
    "after you: do not ask for them, do not say that you noted, scheduled or sent something, and do not say "
    "how to get a person. You cannot write anything down or pass it on to the team. Their phone number or email address is for this request, so do not warn about it."
)
_SENT_RULE = (
    "A request for an appointment went to the support team. If the caller's last words ask about that "
    f"request, want to change it, or want to tell the team something: {_TEAM_DOES}. Say that. If the number or address was wrong, they must "
    "ask for a person again, to make a new request. For all other words, also a thank you, answer as always "
    "and do not talk about the request."
)


def is_sent(turns: list) -> bool:
    """Then "The support team will contact you" is true."""
    return rule(turns) == _SENT_RULE


def rule(turns: list) -> str | None:
    """The rule for an answer of Gemma while a request is open, or after it was sent."""
    newest = True
    for turn in reversed(turns):
        if not isinstance(turn, llm.ChatMessage) or turn.role != "assistant":
            continue
        text = (turn.text_content or "").strip()
        if text == SENT:
            return _SENT_RULE
        if is_own_text(text):
            return _OPEN_RULE if newest and text not in _ENDS else None
        newest = False
    return None


# --- the caller's words ------------------------------------------------------


def _plain(text: str) -> str:
    return " ".join(re.findall(r"[^\W_]+(?:'[^\W_]+)*", text.lower().replace("’", "'")))


def _bag(words: str) -> frozenset[str]:
    return frozenset(words.split())


_PROBLEM = re.compile(r"\b(?:does not|doesn't|is not|isn't|not working|stopped|broke|broken|error)\b")
_QUESTION = re.compile(r"(?:(?:and|so|but|okay|ok|wait|um|uh|well) )*(?:how(?! about)|what(?! about)|why|where|who|which|whose)\b")
_ASKS = re.compile(
    r"(?:(?:and|so|but|okay|ok|wait|um|uh|well) )*(?:can|could|will|would|do|does|is|are|should|tell me|show me)\b"
)
_STOP = re.compile(
    r"(?:(?:no|oh|okay|ok|actually|please|sorry|wait|um|uh|just|well|then) )*"
    r"(?:never ?mind|cancel|stop|forget|leave it|skip it|not (?:now|interested)|no(?:pe)?|nah"
    r"|i (?:do not|don't) (?:want|need)|i changed my mind|no(?: thanks| thank you)? (?:i'll|i will|i can) (?:try|call|ask|wait|come|manage|do)\b.*)"
    r"(?: (?:it|that|this|to|an?|the|any|appointment|request|anymore|any more|more|please|thanks|thank you|now|no|okay|ok"
    r"|it's|fine|i'm|good|i|don't|do not|want|need))*"
)
_REPEAT = re.compile(
    r"(?:(?:um|uh|oh|sorry|please) )*(?:pardon(?: me)?|sorry|huh|what|excuse me|what was that|what did you (?:say|ask)"
    r"|(?:(?:can|could) you )?(?:say|repeat)(?: (?:that|it|the question))?(?: again)?|i (?:didn't|did not) (?:hear|get|understand)(?: (?:that|you|it))?)"
    r"(?: please)?"
)
_HOLD = re.compile(
    r"(?:(?:um|uh|oh|okay|ok|yes|please|just|sorry) )*(?:wait|hold on|hang on|one moment|one second|just a (?:moment|second|minute)"
    r"|a moment|give me|let me (?:think|see|check|look|find|get)|i (?:have to|need to|must) (?:look|check|find|think)"
    r"|i'm (?:looking|checking|thinking))\b(?: (?:a|one|second|sec|moment|minute|please|it|that|up|for|my|the|about|number|phone|email"
    r"|address|calendar|on|just|let|me|check|look|see|i|have|to|need))*"
)
_NO = re.compile(r"\b(?:no|nope|nah|not|wrong|incorrect|isn't|ain't)\b")
# More words of a yes: to the offer, and to "Is that correct?".
_OFFER_WORDS = _bag("schedule make book set up appointment time another one later day")
_CHECK_WORDS = _bag("my number phone email address mail got right correct exactly all so works")
_RIGHT = _bag("right correct exactly")
# Questions about the request.
_ABOUT_REQUEST = _bag(
    "and so but okay ok um uh well why what for when how long soon fast quickly does do will would can should is it that this "
    "they you your i me my we the a to need want ask asking take takes be until before get gets give tell say have must call "
    "calls contact contacts answer come someone somebody person people team support number phone email address mail time day "
    "please then back usually really know use wait"
)
_HOW_LONG = re.compile(r"\bhow (?:long|soon|fast|quickly)\b|\bwhen (?:will|do|does|can|would)\b")
_WHY = re.compile(r"\bwhy\b|\bwhat (?:for|do you (?:need|want|use)\b.*\bfor)\b")
_UNSURE = re.compile(r"\b(?:don't|do not) know\b|\bnot sure\b|\bno idea\b")


_UNIT = "one two three four five six seven eight nine ten eleven twelve"
_HOUR = rf"(?:\d{{1,2}}(?::\d\d)?|{'|'.join(_UNIT.split())})"
_MONTH = (
    r"(?:january|february|march|april|june|july|august|september|october|november|december"
    r"|may (?:the )?(?:\d|first|second|third|\w+th\b))"
)
_BOTH = r"now|soon|asap|as possible|any ?time|whenever|any day|always|don't care|do not care|you choose|up to you"
_DAY = re.compile(
    rf"\b(?:today|tonight|tomorrow|(?:mon|tues|wednes|thurs|fri|satur|sun)days?|weekends?|weekdays?|christmas|easter|thanksgiving|new year'?s?|weeks?|months?|{_MONTH}"
    r"|days?|every day|\d{1,2}(?:st|nd|rd|th)|(?:the|on) (?:first|second|third|\w+(?:th|first|second|third))\b"
    rf"|\d{{1,2}}/\d{{1,2}}|in {_HOUR} (?:hours?|minutes)|an hour|this (?:morning|afternoon|evening)|{_BOTH})\b"
)
_TIME = re.compile(
    rf"\b(?:morning|afternoon|evening|night|tonight|noon|midday|midnight|lunch(?:time)?|\d{{1,2}}:\d\d|{_HOUR} ?(?:a ?m|p ?m|o'clock|thirty|fifteen)"
    rf"|(?:at|around|about|after|before|by|between|from|until|past|to) {_HOUR}(?! (?:days?|weeks?|months?))"
    rf"|hours?|minutes|all day|{_BOTH})\b"
)
# A new time at the contact: only a real day or clock time. "I'm at work now" is none.
_CLOCK = r"(?:(?:1?\d|2[0-3])(?::\d\d)?|" + "|".join(_UNIT.split()) + ")"
_REAL_TIME = re.compile(
    rf"\b(?:today|tonight|tomorrow|(?:mon|tues|wednes|thurs|fri|satur|sun)days?|weekends?|next (?:week|month)|{_MONTH}"
    r"|\d{1,2}(?:st|nd|rd|th)|on the \w+(?:th|first|second|third|rst)|in the (?:morning|afternoon|evening)|noon|\d{1,2}:\d\d"
    rf"|{_CLOCK} ?(?:a ?m|p ?m|o'clock|thirty|fifteen)|(?:at|around|after|before|between|from|until|make it|half past) {_CLOCK})\b"
)
_CHANGES = re.compile(r"\b(?:make|change|move|call|calls|contact|better|rather|instead|(?:how|what) about)\b")
_TIME_WORD = re.compile(r"\b(?:after|before|when|later|early|late|earlier|next)\b")
_TIME_FILLER = _bag(
    "a an the i i'd i'm i'll my me we you it it's is at on in to for of or and but then maybe perhaps please would like prefer "
    "best better good works work fine okay ok yes yeah um uh well so around about after before between from until by any if "
    "possible can could call be next this that time day let's say how with half quarter past not no thanks thank later early late"
)


class Time(NamedTuple):
    day: bool
    time: bool


def read_time(text: str) -> Time | None:
    """Which parts of a day and time are in the words? None: they are about something else."""
    said = re.sub(r"\b([ap])\.? ?m\b\.?", r"\1m", text.lower().replace("’", "'"))
    said = " ".join(re.findall(r"[\w':/]+", said))
    found = Time(_DAY.search(said) is not None, _TIME.search(said) is not None)
    if _QUESTION.match(said) or _PROBLEM.search(said) or (_ASKS.match(said) and not any(found)):
        return None
    if len(_no_time(said)) >= 3 and not any(found) and not _TIME_WORD.search(said):
        return None
    return found


def _no_time(said: str) -> list[str]:
    """The words that are not about a time."""
    return [w for w in _TIME.sub(" ", _DAY.sub(" ", said)).split() if w not in _TIME_FILLER]


_DIGIT = {w: str(i) for i, w in enumerate(["zero", "one", "two", "three", "four", "five", "six", "seven", "eight", "nine"])}
_DIGIT |= {"nought": "0", "naught": "0"}
_ZERO = ("oh", "o")
_TEEN = {w: str(i) for i, w in enumerate(
    ["ten", "eleven", "twelve", "thirteen", "fourteen", "fifteen", "sixteen", "seventeen", "eighteen", "nineteen"], 10)}
_TENS = {w: i for i, w in enumerate(["twenty", "thirty", "forty", "fifty", "sixty", "seventy", "eighty", "ninety"], 2)}
_SOUNDS = {"to": "2", "too": "2", "for": "4", "ate": "8", "won": "1"}
_TIMES = {"double": 2, "triple": 3}


def _with_digits(words: list[str]) -> list[str]:
    """Spoken numbers as digits: "four one five", "double five", "eight hundred", "twenty six"."""
    out: list[str] = []
    times = 1
    for i, word in enumerate(words):
        after = words[i + 1] if i + 1 < len(words) else ""
        number = _DIGIT.get(word) or _TEEN.get(word) or (word if word.isdigit() else "")
        if word in _TIMES and (after in _DIGIT or after in _ZERO or after.isdigit()):
            times = _TIMES[word]
            continue
        if word in _TENS:
            number = str(_TENS[word]) + ("" if after in _DIGIT and after != "zero" else "0")
        elif word in _ZERO and (times > 1 or after in _DIGIT or (out and out[-1].isdigit())):  # not "Oh 415 ..."
            number = "0"
        elif word in ("hundred", "thousand") and out and out[-1].isdigit():
            number = "00" if word == "hundred" else "000"
        elif word in _SOUNDS and out and (after in _DIGIT or after.isdigit()) and (
            out[-1].isdigit() or (out[-1] in ("is", "it's") and after in _DIGIT)
        ):
            number = _SOUNDS[word]
        out.append(number * times if number else word)
        times = 1
    return out


class Contact(NamedTuple):
    kind: str  # "phone number", "email address", or "" for both
    value: str
    spoken: str


_LEAD = re.compile(
    r"^(?:.*\b(?:(?:phone|email|e mail|number|address|it|that|this)(?: address| number)? is|it's|that's"
    r"|(?:reach|contact|call|text|email|write) me (?:at|on|under|by email at)|(?:use|email|phone|number|address)))\b[\s:,.]*"
)
_EMAIL = re.compile(r"([a-z0-9][a-z0-9._%+-]*)@([a-z0-9-]+(?:\.[a-z0-9-]+)*\.[a-z]{2,})")
_SIGNS = {"dot": ".", "period": ".", "point": ".", "underscore": "_", "dash": "-", "hyphen": "-", "minus": "-", "plus": "+"}
_KNOWN = _bag("gmail googlemail yahoo outlook hotmail icloud aol proton protonmail live msn comcast verizon att me")
_ENDINGS = _bag("com org net edu gov")
_NO_NAME = _bag("yes yeah sure ok okay um uh so well please my is it")


def _spell(text: str) -> str:
    names = {"_": "underscore", "-": "dash", "+": "plus", ".": "dot", "%": "percent"}
    return ", ".join(names.get(ch, ch.upper()) for ch in text)


def _email(text: str) -> Contact | None:
    text = re.sub(rf"\b({'|'.join(_KNOWN)}) ({'|'.join(_ENDINGS)})\b", r"\1 dot \2", text)
    text = re.sub(r"[.,](?=\s)", " ", text)  # "It's john smith. At gmail dot com."
    text = re.sub(r"\b(?:capital|upper ?case|lower ?case|all one word|all lower ?case)\b|\bas in \w+", " ", text)
    found = _EMAIL.search(text)
    before = re.findall(r"[a-z0-9]+", text[: found.start()])[-1:] if found else []
    if found is None or (before and (before[0] in _SIGNS or before[0] in "bcdefghjklmnopqrstuvwxyz")):
        # Spoken: "john dot smith at gmail dot com", "j smith@gmail.com".
        words = _with_digits(re.findall(r"[a-z0-9]+|[@._+-]", _LEAD.sub("", text)))
        ats = [i for i, w in enumerate(words) if w in ("at", "@")]
        if not ats:
            return None
        name, rest = [w for w in words[: ats[-1]] if w not in _NO_NAME], words[ats[-1] + 1 :]
        # "gmail dot com thank you": the address ends with the last part after a dot.
        dots = [i for i, w in enumerate(rest) if w in ("dot", ".") and i + 1 < len(rest)]
        if not name or not dots:
            return None
        joined = [_SIGNS.get(w, w) for w in (*name, "@", *rest[: dots[-1] + 2])]
        found = _EMAIL.fullmatch("".join(joined).strip("."))
        if found is None:
            return None
    name, domain = found[1], found[2]
    parts = [p if p in _KNOWN | _ENDINGS else _spell(p) for p in domain.split(".")]
    return Contact("email address", f"{name}@{domain}", f"{_spell(name)}, at, {' dot '.join(parts)}")


_IN_NUMBER = _bag("um uh then and dash hyphen space area code is the number")


def _runs(text: str) -> list[tuple[str, str]]:
    """The digits in the words, in parts, each with the plus before it."""
    text = re.sub(r"^\W*(?:(?:yes|no|okay|ok)\W+)?(?:oh|o),", " ", text.lower())  # "Oh, four one five"
    words = _with_digits(re.findall(r"\d+|[a-z']+|\+", text))
    runs = [("", "")]
    for word in words:
        digits, plus = runs[-1]
        if word.isdigit():
            runs[-1] = (digits + word, plus)
        elif word in ("plus", "+") and not digits:
            runs[-1] = ("", "+")
        elif word not in _IN_NUMBER:
            runs.append(("", ""))
    return runs


def _digits(text: str) -> tuple[str, str]:
    runs = _runs(text)
    best = max(runs, key=lambda run: len(run[0]))  # "I have one. It is 415 ..."
    return best if len(best[0]) >= 7 else ("".join(digits for digits, _ in runs), best[1])


def _groups(digits: str) -> str:
    head, rest = "", digits
    if len(digits) == 11 and digits[0] == "1":
        head, rest = "1", digits[1:]
    groups = [head] if head else []
    while len(rest) > 4:
        groups.append(rest[:3])
        rest = rest[3:]
    return ", ".join(" ".join(g) for g in [*groups, rest])


def _phone(text: str) -> Contact | None:
    number, *more = re.split(r"\b(?:extension|ext)\b", text)
    digits, plus = _digits(number)
    if not 7 <= len(digits) <= 15:
        return None
    value, spoken = plus + digits, ("plus " if plus else "") + _groups(digits)
    if more and (extension := _digits(more[0])[0][:8]):
        value, spoken = f"{value} ext. {extension}", f"{spoken}, extension {' '.join(extension)}"
    return Contact("phone number", value, spoken)


def _read(text: str) -> Contact | None:
    """One contact, or two different ones: "mary at gmail dot com, and my phone is 415 ..."."""
    whole = _email(text) or _phone(text)
    found = [c for piece in re.split(r"\b(?:or|and)\b", text) if (c := _email(piece) or _phone(piece))]
    if len(found) > 1 and found[0].value != found[1].value:
        both = found[:2]
        spoken = f"this {both[1].kind}: {both[1].spoken}"
        return Contact(both[0].kind, " / ".join(c.value for c in both), f"{both[0].spoken}, and {spoken}")
    if found and found[0].kind == "phone number" and (whole is None or whole.kind != found[0].kind):
        return found[0]  # "mary or 415 555 2671"
    return whole or (found[0] if found else None)


# "Seven one, not one seven": the caller does not want what comes after "not".
_NOT_THIS = re.compile(r"\b(?:not|instead of)\b((?:(?![,;]|\.\s).)*)")


def _split_not(text: str) -> tuple[str, str]:
    """The words without the part after "not", and the digits directly after "not"."""
    wrong = ""
    for part in _NOT_THIS.findall(text):
        first = re.sub(r"^\W*(?:(?:the|my|it's|it is|with|at) )*", "", part)
        if _runs(first)[0][0]:
            wrong += _runs(first)[0][0]
    return _NOT_THIS.sub(" ", text), wrong


def read_contact(text: str) -> Contact | None:
    """A complete phone number or email address in the words."""
    text = text.lower().replace("’", "'").strip().rstrip(".!? ")
    wanted, wrong = _split_not(text)
    if wanted != text:
        found = _wanted_contact(wanted)
        if found or wrong:
            return found
    return _wanted_contact(text)


def _wanted_contact(text: str) -> Contact | None:
    # "415 no sorry 416 555 2671", "415 555 2671, sorry, the last digit is 2"
    first, *later = re.split(r"\b(?:no|sorry|i mean|actually|correction)\b", text)
    for part in reversed(later):
        if found := _read(part):
            return found
    found = _read(first)
    for part in later if found else ():
        found = amend(found, f"no {part}") or found
    return found or _read(text)


_THIS_PHONE = re.compile(
    r"\b(?:this (?:number|phone|one)|same (?:number|phone)|(?:number|phone) (?:i'm|i am) (?:calling|using)|calling (?:you )?from"
    r"|(?:you|already) have (?:it|my (?:phone )?number|my email))\b"
)
_NONE = re.compile(r"\b(?:don't|do not|haven't) (?:have|got|know)\b|\bno (?:phone|number|email)\b|\bwithout (?:a )?(?:phone|email)\b")
_CONTACT_WORDS = _bag("at dot email mail gmail yahoo outlook hotmail com phone number address area code plus underscore dash")


def part_of_contact(text: str) -> bool:
    words = _plain(text).split()
    single = sum(len(w) == 1 for w in words) >= 2  # spelled letters
    return bool(_digits(text)[0]) or single or (len(words) <= 8 and bool(_CONTACT_WORDS & set(words)))


_CLEAR = (
    _TIME_FILLER | _OFFER_WORDS | _CHECK_WORDS | _ABOUT_REQUEST | _CONTACT_WORDS | _IN_NUMBER | _NO_NAME
    | _DIGIT.keys() | _TEEN.keys() | _TENS.keys() | _SIGNS.keys() | _KNOWN | _ENDINGS
    | _bag("yep yeah sure fine great perfect thanks thank double triple oh go ahead nope never mind")
)  # fmt: skip


# The caller names another place in the number: we do not guess.
_ELSEWHERE = re.compile(r"\b(?:first|start|begin\w*|front|middle|second|third|fourth|fifth|area code|missing|forgot)\b")
# In place of the last digits. Without these words, more digits are the rest of a short number.
_INSTEAD = re.compile(rf"{_NO.pattern}|\b(?:last|ends?|sorry|wait|actually|mean|instead|correction|it's|it is)\b")


def _is_short(number: str) -> bool:
    """Possibly the caller says more digits after a pause."""
    return len(number) < (12 if number.startswith("+") else 10)


def amend(old: Contact, text: str) -> Contact | None:
    """ "No, 555 2672." after "415 555 2671": the new digits replace the last ones.
    None: it is not clear."""
    wanted, wrong = _split_not(text.lower())
    if wrong or any(digits for digits, _ in _runs(wanted)):
        text = wanted
    new = next((digits for digits, _ in reversed(_runs(text)) if digits), "")
    number = old.value.partition(" ext")[0]
    if old.kind != "phone number" or not new or _ELSEWHERE.search(text.lower()) or len(new) >= len(number):
        return None
    if wrong and len(wrong) != len(new):
        return None
    if not wrong and _is_short(number) and not _INSTEAD.search(text.lower()):
        return _phone(number + new)
    return _phone(number[: -len(new)] + new)


_MONEY = re.compile(r"\b(?:card|password|pin|money|dollars?|bank|pay|gift|code)\b")


def asks_contact(turns: list, words: str) -> bool:
    """Is this the number or address for the request, also a later correction? It is no fraud."""
    return rule(turns) is not None and part_of_contact(words) and not _MONEY.search(words.lower())


# --- the dialog --------------------------------------------------------------

AGAIN_SECONDS = 12.0  # silence after a question
HOLD_SECONDS = 40.0  # after "wait a moment"
REST_SECONDS = 3.0  # after the first part of a number
SHORT_SECONDS = 1.5  # after a number that can have more digits
MAX_CORRECTIONS = 2
MAX_OTHERS = 2
TRIES = 3
RETRY_SECONDS = 1.0
POST_SECONDS = 5.0
WAIT_SECONDS = 1.5


class Step(enum.Enum):
    CLOSED = "closed"
    OFFER = "offer"
    TIME = "time"
    CONTACT = "contact"
    CHECK = "check"
    HELP = "help"
    SENDING = "sending"


class Appointment:
    """``on_turn`` gets the caller's turns before the LLM does. Never waits."""

    def __init__(
        self,
        *,
        session: Any,
        post: Callable[[dict], Awaitable[None]],
        tell: Callable[..., None],
        yes: Callable[[str], bool],
        topic: Callable[[], str] = lambda: "",
        emergency: Callable[[str], bool] = lambda text: False,
        other_question: Callable[[], bool] = lambda: False,
    ) -> None:
        self._session = session
        self._post = post
        self._tell = tell
        self._yes = yes  # the yes to the offer of a person, also "a person, please" (plan.says_yes)
        self._topic = topic
        self._emergency = emergency
        self._other_question = other_question  # "Do you want to end the call?" is open
        self._watch: asyncio.Task | None = None
        self._sending: asyncio.Task | None = None
        self.close()

    @property
    def active(self) -> bool:
        """The dialog waits for an answer of the caller."""
        return self._step not in (Step.CLOSED, Step.SENDING)

    @property
    def busy(self) -> bool:
        """Also while the request goes out."""
        return self._step is not Step.CLOSED

    def close(self) -> None:
        """A supporter joined, or the caller speaks about something else."""
        for task in (self._watch, self._sending):
            if task is not None and task is not asyncio.current_task():
                task.cancel()
        self._watch = self._sending = None
        self._step = Step.CLOSED
        self._prompt = ""
        self._time: list[str] = []
        self._asked_time = False
        self._parts: list[str] = []  # of a contact
        self._contact: Contact | None = None
        self._failures = 0  # no complete contact in the words
        self._corrections = 0
        self._others = 0  # turns with other words, one after the other
        self._question = ""

    def open(self) -> None:
        """The caller hears ``OFFER`` now."""
        self.close()
        logger.info("appointment: offer")
        self._question = self._topic()  # before the answers to this dialog
        self._step, self._prompt = Step.OFFER, OFFER_AGAIN
        self._wait(AGAIN_SECONDS, self._silence)

    def takes(self, text: str) -> bool:
        """Is this turn an answer to the open question? Without a side effect."""
        return self.active and self._next(text) is not None

    def on_turn(self, text: str) -> bool:
        """True: the LLM must not answer. False: the LLM answers, and the dialog then asks again."""
        if not self.active:
            return False
        action = self._next(text)
        if action is not None:
            self._others = 0
            action()
            return True
        logger.info("appointment: other words at step %s", self._step.value)
        self._others += 1
        if self._emergency(text):
            self.close()
        elif self._others > MAX_OTHERS:
            self.close()
            self._tell(NOT_SENT, after_answer=True)
        else:
            self._ask(self._prompt, after_answer=True)
        return False

    def is_unclear(self, text: str) -> bool:
        """Does an answer have words that are not about the time or the contact? "Yes, now, he is
        shaking on the floor." Then the plan must look for an emergency before ``on_turn``."""
        said = _plain(text)
        return self.takes(text) and any(w not in _CLEAR and not w.isdigit() for w in _no_time(said))

    def _next(self, text: str) -> Callable[[], None] | None:
        said = _plain(text)
        if not said:
            return lambda: None
        if self._emergency(text):
            return None
        if self._step is Step.HELP:
            return self._ask_again if _REPEAT.fullmatch(said) else partial(self._send, True, text)
        if self._step is Step.CHECK:
            return self._at_check(text, said) or self._general(text, said)
        if action := self._general(text, said):
            return action
        if _STOP.fullmatch(said) and self._prompt != ANY_TIME:
            return lambda: self._end(CANCELLED)
        return {Step.OFFER: self._at_offer, Step.TIME: self._at_time, Step.CONTACT: self._at_contact}[
            self._step
        ](text, said)

    def _general(self, text: str, said: str) -> Callable[[], None] | None:
        """Words that can come at each step."""
        if _HOLD.fullmatch(said):
            return self._hold
        if set(said.split()) <= _ABOUT_REQUEST:
            if _HOW_LONG.search(said):
                return partial(self._ask_again, HOW_LONG)
            if _WHY.search(said):
                return partial(self._ask_again, WHY)
        if self._says_yes(said):
            return None if self._step in (Step.OFFER, Step.CHECK) or self._prompt == ANY_TIME else self._ask_again
        return self._ask_again if _REPEAT.fullmatch(said) else None

    def _says_yes(self, said: str) -> bool:
        """The rules of the risk question, without the words of this dialog."""
        more = _CHECK_WORDS if self._step is Step.CHECK else _OFFER_WORDS
        words = said.split()
        if _NO.search(said) and "why not" not in said:
            return False
        if self._step is Step.CHECK and _RIGHT & set(words):
            words = ["yes", *words]
        return self._yes(" ".join(w for w in words if w not in more))

    def _at_offer(self, text: str, said: str) -> Callable[[], None] | None:
        if self._says_yes(said):
            return partial(self._accepted, "")
        found = read_time(text)
        return partial(self._accepted, text) if found and any(found) and not said.startswith("no ") else None

    def _accepted(self, text: str) -> None:
        self._step = Step.TIME
        if text:
            self._add_time(text, read_time(text) or Time(False, False))
        else:
            self._ask(TIME)

    def _at_time(self, text: str, said: str) -> Callable[[], None] | None:
        found = read_time(text)
        if self._prompt == ANY_TIME and not (found and any(found)):
            if self._says_yes(said) or _UNSURE.search(said):
                return partial(self._add_time, "Any time.", Time(True, True))
            return partial(self._ask, TIME) if _STOP.fullmatch(said) else None
        if _UNSURE.search(said) and not self._time and not (found and any(found)):
            return partial(self._ask, ANY_TIME)
        if re.fullmatch(_HOUR, said):
            found = Time(False, True)
        if found is None:
            return None
        if self._asked_time and not self._time and not any(found) and not _TIME_WORD.search(said):
            return None  # two times no word about a time
        return partial(self._add_time, text, found)

    def _add_time(self, text: str, found: Time) -> None:
        if any(found) or self._asked_time or _TIME_WORD.search(_plain(text)):
            self._time.append(text.strip())
        both = read_time(" ".join(self._time)) or found
        if self._asked_time or all(both):
            self._step = Step.CONTACT
            contact = read_contact(text)  # "Tomorrow at ten, my number is 415 555 2671."
            if contact is not None and (contact.kind != "phone number" or len(contact.value) >= 10):
                self._check(contact)
            else:
                self._ask(CONTACT)
            return
        self._asked_time = True
        self._ask(TIME_OF_DAY if both.day else DAY if both.time else TIME)

    def _at_contact(self, text: str, said: str) -> Callable[[], None] | None:
        # "415", a pause, "555 2671". The whole number again is not the rest of it.
        alone = read_contact(text)
        long = alone is not None and (alone.kind == "email address" or len(alone.value) >= 10)
        found = alone if long or not self._parts else read_contact(" ".join([*self._parts, text])) or alone
        if found is not None:
            return partial(self._check_soon, text, found)
        if _THIS_PHONE.search(said):
            return partial(self._no_contact, "", NO_NUMBER_HERE)
        if _NONE.search(said):
            return lambda: self._end(NO_CONTACT)
        if action := self._new_time(text, said):
            return action
        if _QUESTION.match(said) or _ASKS.match(said) or _PROBLEM.search(said):
            return None
        # "It's john smith", and after a pause "at gmail dot com".
        return partial(self._part, text) if part_of_contact(text) or len(said.split()) <= 4 else None

    def _new_time(self, text: str, said: str) -> Callable[[], None] | None:
        """ "No, better on Friday at four." The request then has both, in the order of the caller."""
        spoken = re.sub(r"\b([ap])\.? ?m\b\.?", r"\1m", " ".join(re.findall(r"[\w':]+", text.lower().replace("’", "'"))))
        asks = "?" in text or _QUESTION.match(said) or _ASKS.match(said) or _PROBLEM.search(said)
        if not _REAL_TIME.search(spoken) or (asks and not _CHANGES.search(said)):
            return None
        if len(_digits(" ".join(_no_time(said)))[0]) >= 3:
            return None  # a number

        def change() -> None:
            self._time.append(text.strip())
            self._ask_again(NEW_TIME)

        return change

    def _part(self, text: str) -> None:
        self._parts.append(text.strip(" .,!?"))
        digits = _digits(" ".join(self._parts))[0]
        say = CONTACT_AGAIN
        if digits and len(digits) < 7 and not _CONTACT_WORDS & {"at", "dot"} & set(_plain(text).split()):
            say = f"I have {_groups(digits)} so far. Please say the rest."
        self._wait(REST_SECONDS, partial(self._no_contact, " ".join(self._parts), say))

    def _no_contact(self, words: str, say: str) -> None:
        self._failures += 1
        if self._failures > MAX_CORRECTIONS:
            if words:
                self._contact = Contact("", words, "")
                self._checked(False)
            else:
                self._end(NO_CONTACT)
            return
        self._ask(say)

    def _check_soon(self, text: str, found: Contact) -> None:
        """A short number can have more digits after a pause."""
        if found.kind == "phone number" and _is_short(found.value):
            self._parts.append(text.strip(" .,!?"))
            self._wait(SHORT_SECONDS, partial(self._check, found))
        else:
            self._check(found)

    def _check(self, found: Contact) -> None:
        self._contact, self._parts = found, []
        self._step = Step.CHECK
        self._ask(f"I have this {found.kind}: {found.spoken}. Is that correct?")

    def _at_check(self, text: str, said: str) -> Callable[[], None] | None:
        if re.search(r"\b(?:never ?mind|cancel|forget it)\b", said):
            return lambda: self._end(CANCELLED)
        if action := self._new_time(text, said):
            return action
        new = read_contact(text)
        if new is None or _is_short(new.value):  # a part: the last digits, or the rest
            part = new is None or len(new.value) < len(self._contact.value)
            amended = amend(self._contact, text)
            new = amended if part and self._contact.kind == "phone number" else amended or new
        if new is not None:
            same = new.value == self._contact.value and not _NO.search(said)
            return partial(self._checked, True) if same else partial(self._correct, new)
        if self._says_yes(said):
            return partial(self._checked, True)
        if _QUESTION.match(said) or _ASKS.match(said) or _PROBLEM.search(said):
            return None
        if _NO.search(said) or _digits(text)[0]:
            return partial(self._correct, None)
        return self._unclear if len(said.split()) <= 3 else None  # "Hmm."

    def _unclear(self) -> None:
        self._failures += 1
        if self._failures > MAX_CORRECTIONS:
            self._checked(False)
        else:
            self._ask_again()

    def _correct(self, new: Contact | None) -> None:
        self._corrections += 1
        if self._corrections > MAX_CORRECTIONS:
            self._contact = new or self._contact
            self._checked(False)
        elif new is not None:
            self._check(new)
        else:
            self._step = Step.CONTACT
            self._ask(CONTACT_AGAIN)

    def _checked(self, confirmed: bool) -> None:
        if not confirmed and self._contact is not None:
            self._contact = self._contact._replace(value=self._contact.value[:150] + NOT_CONFIRMED)
        if self._question:
            self._send(True)
        else:
            self._step = Step.HELP
            self._ask(HELP)

    def _hold(self) -> None:
        self._tell(TAKE_TIME)
        self._wait(HOLD_SECONDS, self._silence)

    def _ask_again(self, before: str = "") -> None:
        """The open question, after the answer to a question of the caller."""
        prompt = self._prompt
        self._ask(f"{before} {prompt}".strip())
        self._prompt = prompt

    def _ask(self, text: str, *, after_answer: bool = False) -> None:
        self._prompt = text
        self._tell(text, after_answer=after_answer)
        self._wait(AGAIN_SECONDS, self._silence)

    def _end(self, text: str) -> None:
        logger.info("appointment: no request, step %s", self._step.value)
        self.close()
        self._tell(text)

    def _silence(self) -> None:
        """No answer: ask one more time. Then send what is there, or stop."""
        self._tell(self._prompt)
        self._wait(AGAIN_SECONDS, self._give_up)

    def _give_up(self) -> None:
        if self._contact is not None and self._step in (Step.CHECK, Step.HELP):
            self._send(self._step is Step.HELP)
        else:
            self._end(CANCELLED)

    def _wait(self, seconds: float, action: Callable[[], None]) -> None:
        if self._watch is not None and self._watch is not asyncio.current_task():
            self._watch.cancel()
        self._watch = asyncio.create_task(self._after_silence(seconds, action))

    async def _after_silence(self, seconds: float, action: Callable[[], None]) -> None:
        loop = asyncio.get_running_loop()
        since = loop.time()
        while loop.time() - since < seconds:
            await asyncio.sleep(0.05)
            agent_speaks = self._session.agent_state in ("speaking", "thinking")
            if agent_speaks or self._session.user_state == "speaking" or self._other_question():
                since = loop.time()
        action()

    # --- the request ---------------------------------------------------------

    def _body(self, confirmed: bool) -> dict:
        contact = self._contact.value if self._contact is not None else ""
        if not confirmed and not contact.endswith(NOT_CONFIRMED):
            contact = contact[:150] + NOT_CONFIRMED
        return {
            "client_event_id": str(ULID()),
            "preferred_time": " ".join(self._time)[:500],
            "contact": contact,
            "question": self._question[:2000],
            "occurred_at": datetime.now(UTC).isoformat(),
        }

    def _send(self, confirmed: bool, question: str = "") -> None:
        self._question = self._question or question.strip()
        body = self._body(confirmed)
        if self._watch is not None and self._watch is not asyncio.current_task():
            self._watch.cancel()
        self._watch = None
        self._step = Step.SENDING
        self._sending = asyncio.create_task(self._send_and_tell(body))

    async def _send_and_tell(self, body: dict) -> None:
        post = asyncio.create_task(self._deliver(body))
        try:
            done, _ = await asyncio.wait({post}, timeout=WAIT_SECONDS)
            if not done:
                self._tell(WAIT)
            text = await post
        finally:
            post.cancel()
        self._sending = None
        self.close()
        self._tell(text, gate=True)

    async def _deliver(self, body: dict) -> str:
        for attempt in range(TRIES):
            if attempt:
                await asyncio.sleep(RETRY_SECONDS * attempt)
            try:
                await self._post(body)
                logger.info("appointment: stored id=%s", body["client_event_id"])
                return SENT
            except httpx.HTTPStatusError as exc:
                code = exc.response.status_code
                logger.warning("appointment: attempt %d failed: HTTP %d", attempt + 1, code)
                if code == 429:
                    return TOO_MANY
                if code < 500:
                    break
            except Exception as exc:  # noqa: BLE001 -- the type only: no words of the caller
                logger.warning("appointment: attempt %d failed: %s", attempt + 1, type(exc).__name__)
        logger.error("appointment: request not stored id=%s", body["client_event_id"])
        return FAILED

    async def aclose(self) -> None:
        """The call ended. With a time and a contact, the caller still gets the appointment."""
        if self._sending is not None:
            await asyncio.wait({self._sending}, timeout=2 * POST_SECONDS)
        elif self._contact is not None and self._step in (Step.CHECK, Step.HELP):
            body = self._body(self._step is Step.HELP)
            self.close()
            await self._deliver(body)
        self.close()
