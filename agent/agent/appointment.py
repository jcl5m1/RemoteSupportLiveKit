"""No support person is available: ask the caller for a time and a contact (#2909).

    agent:  OFFER                          caller: "Yes, please."
    agent:  TIME                           caller: "Tomorrow."
    agent:  TIME_OF_DAY                    caller: "At three in the afternoon."
    agent:  CONTACT                        caller: "415 555 2671."
    agent:  "I have this phone number: 4 1 5, 5 5 5, 2 6 7 1. Is that correct?"
    agent:  SENT

Fixed texts and rules, no LLM. The time stays in the caller's own words. Words that are no
answer to the question close the dialog, and the turn takes its normal way. The contact is
never in a log line.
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
NOT_CONFIRMED = " (not confirmed by the caller)"
_TEXTS = frozenset({
    OFFER, OFFER_AGAIN, TIME, TIME_OF_DAY, DAY, CONTACT, CONTACT_AGAIN, NO_NUMBER_HERE, HELP, TAKE_TIME,
    WAIT, SENT, FAILED, TOO_MANY, CANCELLED, NO_CONTACT,
})  # fmt: skip
_READ_BACK = re.compile(
    r"I have this (?:phone number|email address): .+\. Is that correct\?|I have .+ so far\. Please say the rest\."
)


def is_own_text(text: str) -> bool:
    return text in _TEXTS or _READ_BACK.fullmatch(text) is not None


# --- the caller's words ------------------------------------------------------


def _plain(text: str) -> str:
    return " ".join(re.findall(r"[^\W_]+(?:'[^\W_]+)*", text.lower().replace("’", "'")))


def _bag(words: str) -> frozenset[str]:
    return frozenset(words.split())


# In doubt the dialog stops, and the AI decides if it is an emergency.
_DANGER = re.compile(
    r"\b(?:breath\w*|bleed\w*|blood|unconscious|faint\w*|chok\w*|fire|smoke|burn\w*|gas|chest|stroke|overdose"
    r"|poison\w*|suicide|kill\w*|die|dying|dead|emergency|ambulance|police|hurts?|injur\w*|fell|collapsed"
    r"|drown\w*|attack\w*|trapped|heart|wake (?:up|him|her|them)|911|112|999)\b"
)
_PROBLEM = re.compile(r"\b(?:does not|doesn't|is not|isn't|not working|stopped|broke|broken|error)\b")
_QUESTION = re.compile(r"(?:(?:and|so|but|okay|ok|wait|um|uh|well) )*(?:how(?! about)|what(?! about)|why|where|who|which|whose)\b")
_ASKS = re.compile(
    r"(?:(?:and|so|but|okay|ok|wait|um|uh|well) )*(?:can|could|will|would|do|does|is|are|should|tell me|show me)\b"
)
_STOP = re.compile(
    r"(?:(?:no|oh|okay|ok|actually|please|sorry|wait|um|uh|just|well|then) )*"
    r"(?:never ?mind|cancel|stop|forget|leave it|skip it|not (?:now|interested)|no(?:pe)?|nah"
    r"|i (?:do not|don't) (?:want|need)|i changed my mind)"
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
_YES = _bag("yes yeah yep yup sure ok okay please correct right exactly absolutely definitely perfect course do good great")
_YES_MORE = _YES | _bag(
    "i i'd would like want to that that's it it's is works sounds very much thanks thank you of let's let us schedule make an a "
    "think the appointment one for me time another um uh oh well so and number email address all be nice fine"
)
_NO = re.compile(r"\b(?:no|nope|nah|not|wrong|incorrect|isn't)\b")


def _says_yes(said: str) -> bool:
    words = set(said.split())
    return bool(words & _YES) and words <= _YES_MORE


_UNIT = "one two three four five six seven eight nine ten eleven twelve"
_HOUR = rf"(?:\d{{1,2}}(?::\d\d)?|{'|'.join(_UNIT.split())})"
_MONTH = (
    r"(?:january|february|march|april|june|july|august|september|october|november|december"
    r"|may (?:the )?(?:\d|first|second|third|\w+th\b))"
)
_BOTH = r"now|soon|asap|as possible|any ?time|whenever|any day|always|don't care|do not care|you choose|up to you"
_DAY = re.compile(
    rf"\b(?:today|tonight|tomorrow|(?:mon|tues|wednes|thurs|fri|satur|sun)days?|weekend|weekdays?|weeks?|months?|{_MONTH}"
    r"|days?|every day|\d{1,2}(?:st|nd|rd|th)|(?:the|on) (?:first|second|third|\w+(?:th|first|second|third))\b"
    rf"|\d{{1,2}}/\d{{1,2}}|in {_HOUR} (?:hours?|minutes)|an hour|this (?:morning|afternoon|evening)|{_BOTH})\b"
)
_TIME = re.compile(
    rf"\b(?:morning|afternoon|evening|night|tonight|noon|midday|midnight|lunch(?:time)?|\d{{1,2}}:\d\d|{_HOUR} ?(?:a ?m|p ?m|o'clock|thirty|fifteen)"
    rf"|(?:at|around|about|after|before|by|between|from|until|past|to) {_HOUR}(?! (?:days?|weeks?|months?))"
    rf"|hours?|minutes|all day|{_BOTH})\b"
)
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
    left = [w for w in _TIME.sub(" ", _DAY.sub(" ", said)).split() if w not in _TIME_FILLER]
    if len(left) >= (4 if any(found) or _TIME_WORD.search(said) else 3) and not all(found):
        return None
    return found


_DIGIT = {w: str(i) for i, w in enumerate(["zero", "one", "two", "three", "four", "five", "six", "seven", "eight", "nine"])}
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
        elif word in _ZERO and out and (times > 1 or out[-1].isdigit() or after in _DIGIT):  # not "Oh, 415 ..."
            number = "0"
        elif word in ("hundred", "thousand") and out and out[-1].isdigit():
            number = "00" if word == "hundred" else "000"
        elif word in _SOUNDS and out and out[-1].isdigit() and (after in _DIGIT or after.isdigit()):
            number = _SOUNDS[word]
        out.append(number * times if number else word)
        times = 1
    return out


class Contact(NamedTuple):
    kind: str  # "phone number" or "email address"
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


def _digits(text: str) -> tuple[str, str]:
    """The digits in the words, and the plus before them."""
    words = _with_digits(re.findall(r"\d+|[a-z']+|\+", text.lower()))
    runs = [("", "")]
    for word in words:
        digits, plus = runs[-1]
        if word.isdigit():
            runs[-1] = (digits + word, plus)
        elif word in ("plus", "+") and not digits:
            runs[-1] = ("", "+")
        elif word not in _IN_NUMBER:
            runs.append(("", ""))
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


def read_contact(text: str) -> Contact | None:
    """A complete phone number or email address in the words."""
    text = text.lower().replace("’", "'").strip().rstrip(".!? ")
    # "415 no sorry 416 555 2671", "my number is ... or my email is ..."
    for part in (*reversed(re.split(r"\b(?:no|sorry|i mean|actually|correction)\b", text)[1:]), text):
        pieces = re.split(r"\b(?:or|and)\b", part)
        for piece in (part, *pieces) if len(pieces) > 1 and _email(part) is None else (part,):
            if found := _email(piece) or _phone(piece):
                return found
    return None


_THIS_PHONE = re.compile(
    r"\b(?:this (?:number|phone|one)|same (?:number|phone)|(?:number|phone) (?:i'm|i am) (?:calling|using)|calling (?:you )?from)\b"
)
_NONE = re.compile(r"\b(?:don't|do not|haven't) (?:have|got|know)\b|\bno (?:phone|number|email)\b|\bwithout (?:a )?(?:phone|email)\b")
_CONTACT_WORDS = _bag("at dot email mail gmail yahoo outlook hotmail com phone number address area code plus underscore dash")


def _part_of_contact(text: str) -> bool:
    words = _plain(text).split()
    single = sum(len(w) == 1 for w in words) >= 2  # spelled letters
    return bool(_digits(text)[0]) or single or (len(words) <= 8 and bool(_CONTACT_WORDS & set(words)))


# --- the dialog --------------------------------------------------------------

AGAIN_SECONDS = 12.0  # silence after a question
HOLD_SECONDS = 40.0  # after "wait a moment"
REST_SECONDS = 3.0  # after the first part of a number
SHORT_SECONDS = 1.5  # after a number that can have more digits
MAX_CORRECTIONS = 2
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
        topic: Callable[[], str] = lambda: "",
        emergency: Callable[[str], bool] = lambda text: False,
        other_question: Callable[[], bool] = lambda: False,
    ) -> None:
        self._session = session
        self._post = post
        self._tell = tell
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
        self._question = ""

    def open(self) -> None:
        """The caller hears ``OFFER`` now."""
        self.close()
        logger.info("appointment: offer")
        self._step, self._prompt = Step.OFFER, OFFER_AGAIN
        self._wait(AGAIN_SECONDS, self._silence)

    def takes(self, text: str) -> bool:
        """Is this turn an answer to the open question? Without a side effect."""
        return self.active and self._next(text) is not None

    def on_turn(self, text: str) -> bool:
        """True: the LLM must not answer. False: the dialog is closed."""
        if not self.active:
            return False
        action = self._next(text)
        if action is None:
            logger.info("appointment: other words at step %s", self._step.value)
            self.close()
            return False
        action()
        return True

    def _next(self, text: str) -> Callable[[], None] | None:
        said = _plain(text)
        if not said:
            return lambda: None
        if self._emergency(text):
            return None
        # At HELP, "my gas stove" is the answer. An address can have such a word.
        if self._step is Step.CONTACT:
            danger = not read_contact(text) and _DANGER.search(re.sub(r"\d+", " ", said))
        else:
            danger = self._step is not Step.HELP and _DANGER.search(said)
        if danger:
            return None
        if _REPEAT.fullmatch(said):
            return lambda: self._ask(self._prompt)
        if _HOLD.fullmatch(said):
            return self._hold
        if self._step is not Step.CHECK and _STOP.fullmatch(said):
            return lambda: self._end(CANCELLED)
        return {
            Step.OFFER: self._at_offer,
            Step.TIME: self._at_time,
            Step.CONTACT: self._at_contact,
            Step.CHECK: self._at_check,
            Step.HELP: lambda text, _: partial(self._send, True, text),
        }[self._step](text, said)

    def _at_offer(self, text: str, said: str) -> Callable[[], None] | None:
        if _says_yes(said):
            return partial(self._accepted, "")
        found = read_time(text)
        return partial(self._accepted, text) if found and any(found) else None

    def _accepted(self, text: str) -> None:
        self._question = self._topic()
        self._step = Step.TIME
        if text:
            self._add_time(text, read_time(text) or Time(False, False))
        else:
            self._ask(TIME)

    def _at_time(self, text: str, said: str) -> Callable[[], None] | None:
        found = read_time(text)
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
        if _QUESTION.match(said) or _ASKS.match(said) or _PROBLEM.search(said) or not _part_of_contact(text):
            return None
        return partial(self._part, text)

    def _part(self, text: str) -> None:
        self._parts.append(text)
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
        if say == CONTACT_AGAIN:
            self._parts = []
        self._ask(say)

    def _check_soon(self, text: str, found: Contact) -> None:
        """A short number can have more digits after a pause."""
        if found.kind == "phone number" and len(found.value) < 10:
            self._parts.append(text)
            self._wait(SHORT_SECONDS, partial(self._check, found))
        else:
            self._check(found)

    def _check(self, found: Contact) -> None:
        self._contact, self._parts = found, []
        self._step = Step.CHECK
        self._ask(f"I have this {found.kind}: {found.spoken}. Is that correct?")

    def _at_check(self, text: str, said: str) -> Callable[[], None] | None:
        new = read_contact(text)
        if new is not None:
            same = self._contact is not None and new.value == self._contact.value
            if same and set(said.split()) & _YES and not _NO.search(said):
                return partial(self._checked, True)
            return partial(self._correct, new)
        if _says_yes(said) and not _NO.search(said):
            return partial(self._checked, True)
        if re.search(r"\b(?:never ?mind|cancel|forget it)\b", said):
            return lambda: self._end(CANCELLED)
        if _NO.search(said) or _part_of_contact(text):
            return partial(self._correct, None)
        if len(said.split()) <= 5 and not _QUESTION.match(said) and not _PROBLEM.search(said):
            return self._unclear  # "Hmm."
        return None

    def _unclear(self) -> None:
        self._failures += 1
        if self._failures > MAX_CORRECTIONS:
            self._checked(False)
        else:
            self._ask(self._prompt)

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

    def _ask(self, text: str) -> None:
        self._prompt = text
        self._tell(text)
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
