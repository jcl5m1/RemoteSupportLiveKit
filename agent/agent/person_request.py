"""The caller asks for a person: alert the supporters on duty (#2666).

This is fixed text, not LLM output. An LLM can say that it connects somebody when it
does not. Here the backend answers what really happened, and the caller hears that.
It also works with the AI off and while the LLM is down.

**The caller can say an emergency in the same sentence.** So:

* Only a sentence with nothing else in it ("I want to talk to a person, please") keeps
  the LLM out. For all other sentences, the LLM answers first. The alert goes out at the
  same time, without a word. Its text comes after the answer, or not at all. There is no
  list of emergency words, because such a list always has gaps.
* "My chest hurts." and then "I need a human" can be two turns. The second one stops the
  answer to the first one. So the LLM also answers when such words wait for an answer.
* Each text is short, and the caller can interrupt it.
* If it is not sure that the caller wants a person, the agent asks. Also after the LLM.
"""

from __future__ import annotations

import asyncio
import enum
import json
import logging
import re
import time
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime

from livekit import rtc
from livekit.agents import AgentSession, llm

from . import appointment
from .appointment import Appointment
from .state import AgentMode, SessionState

logger = logging.getLogger("support-agent.person")

# Used only after a restart of the agent; else the backend says it.
ANSWER_SECONDS = 120.0
# After a restart later than this, the caller does not hear about an old alert.
RESTART_SECONDS = 300.0
CONFIRM_SECONDS = 12.0
QUIET_SECONDS = 0.6
QUIET_MAX_SECONDS = 60.0
LLM_SECONDS = 20.0
WAIT_SECONDS = 0.5
# After "yes" to a risky question, the caller can go on: "... I accept sole responsibility".
MORE_SECONDS = 2.5
MORE_AFTER_SPEECH_SECONDS = 4.0  # the words come some time after the speech
MORE_MAX_SECONDS = 15.0
ONE_MOMENT_SECONDS = 1.0
# Older words that got no answer (for example with the AI off) do not count.
UNANSWERED_SECONDS = 60.0

# --- the words of the caller --------------------------------------------


class Wish(enum.IntEnum):
    NO = 0
    ASK = 1  # possibly: ask the caller
    YES = 2


class Earlier(enum.IntEnum):
    """Did the caller hear about an alert in this call? Then "try again" is a request."""

    NO = 0
    ALERT = 1
    LAST = 2  # the last text of the agent was about it


_KIND = r"(?:(?:real|live|actual|human|support|customer support|customer service) )"
# Clear also without "talk to": "I want a human".
_CLEAR = (
    rf"(?:{_KIND}+(?:person|people|human|being|agent|operator|representative|rep|assistant)"
    r"|human(?: being)?|operator|representative|supporter)"
)
_ANYONE = (
    rf"(?:{_CLEAR}|person|people|someone(?: else)?|somebody(?: else)?|agent|support(?: team| staff)?"
    r"|customer (?:support|service)|(?:the |your )(?:manager|supervisor|team|staff))"
)
_A = r"(?:(?:a|an|the|some|any|another|your|one of your|with a|with an) )?"
_WANT = (
    r"(?:i (?:really |just |still )?(?:want|need|wish|have|would like|prefer) to|i'd (?:like|prefer|rather)(?: to)?"
    r"|i wanna|(?:can|could|may|can't|couldn't) i(?: please| just)?|let me|how (?:can|do|could) i"
    r"|is it possible to|i (?:want|need) you to let me|^please)"
)
_REQUEST = re.compile(
    rf"(?:\b|^)(?:(?:{_WANT} |^)(?:talk|speak|chat) (?:to|with) {_A}{_ANYONE}"
    rf"|(?:connect|transfer|hand|pass|put) me (?:over |through |on )?(?:to |with ){_A}{_ANYONE}"
    rf"|(?:ask|asking) for {_A}{_ANYONE}"
    rf"|(?:get|give|find|send|bring|call|alert|notify|page|contact|reach)(?: me| in)? {_A}(?:{_CLEAR}|person)"
    r"|(?:call|alert|notify|contact|get) (?:the |your )?(?:support|customer service)(?: team| staff)?"
    rf"|(?:i (?:really |just |still )?(?:want|need|would like|prefer)|i'd (?:like|prefer|rather have)) {_A}(?:{_CLEAR}|person)"
    rf"|{_ANYONE} (?:that |who )?i (?:can|could) (?:talk|speak) (?:to|with))(?![\w'])"
)
# "Send the alert again" (#2806). The caller must ask for it: "the app should send an
# alert", "the phone calls them again" are no requests.
_AGAIN = r"(?:again|once more|once again|one more time|another time|a second time|a third time)"
_CMD = (
    r"(?:^|\b(?:please|can you|could you|will you|would you|can't you|i (?:want|need|told|asked) you to"
    r"|you (?:should|must|have to|need to)|and|then|now|just|so|but|again|yes|ok|okay|no|hey"
    r"|(?:nobody|no one)(?: has| is)? (?:came|come|coming|joined|answered|here)"
)
_ORDER = rf"{_CMD}) )"  # to the agent
_CMD += r"|i (?:want|would like|need) to|i'd like to|(?:can|could) (?:i|we)|let's|let us) )"
_THEM = (
    r"(?:them|him|her|everyone|everybody|someone(?: else)?|somebody(?: else)?|anyone(?: else)?|anybody(?: else)?"
    r"|the others|(?:the |your )?(?:support )?(?:team|staff|people|persons?|supporters?)|(?:the )?support)"
)
_ALERT_AGAIN = re.compile(
    rf"{_CMD}(?:(?:re ?send|send|repeat|trigger)(?: out)?(?: them| him| her)?(?: out)?"
    r" (?:the |an |another |a new |a second |one more |that |your )(?:(?:same|new|support) )?alerts?(?: out)?"
    rf"|try (?:{_AGAIN} )?to (?:get|reach|find|call|contact|alert)(?: me)? (?:{_ANYONE}|{_THEM})"
    rf"|(?:ask|call|look) {_AGAIN} for {_A}{_ANYONE})(?![\w'])"
    rf"|{_ORDER}(?:alert|notify) (?!everyone|everybody|him|her){_THEM}(?![\w'])"
)
# Only after an alert in this call.
_AFTER_ALERT = re.compile(
    rf"{_ORDER}(?:(?:call|tell|ask|alert|notify|contact|page|ping|message|ring|try|reach|get|inform|remind)(?: for)? {_THEM} {_AGAIN}"
    rf"|(?:send|make|do|give)(?: them)? (?:another|a new|a second|one more) (?:one|request|call|message|notification)"
    rf"|(?:repeat|renew|re ?send) (?:the|my|that) (?:request|call|notification))(?![\w'])"
)
# "Now call them", "Get me somebody": only as the next words after our text about an alert.
_JUST_AFTER = re.compile(
    rf"{_ORDER}(?:(?:call|contact|reach) (?!him\b|her\b){_THEM}|(?:get|find|call|contact|reach|send|bring)(?: me| in)? {_ANYONE})(?![\w'])"
)
# "I will try again" is no request.
_BARE_AGAIN = re.compile(
    rf"(?:{_ORDER}|^)(?:(?:try|send|do)(?: it| that)? {_AGAIN}|send it|{_AGAIN}|try {_AGAIN})(?: please| now)*$"
)
_ALONE = re.compile(
    rf"{_A}(?:{_KIND}+(?:person|human|agent|operator|representative)|operator|representative"
    r"|(?:person|human|agent)(?= please))(?: please| now)*"
)
# The words before give another meaning: "do not call support", "if I want to
# talk to a person". "Say" and "want me to" are the agent's own voice, from the
# speaker of the phone.
_BEFORE = re.compile(
    r"(?:\b(?:don't|dont|do not|not|never|no need to|if|when|unless|did you|have you|did i|he|she|they"
    r"|told me to|want me to|said|says|say)(?: \w+){0,1}) ?$"
)
# The words after that keep the meaning. With other words, the person can be somebody
# else ("the operator manual", "support for my bank"): ask the caller.
_AFTER = re.compile(
    r" (?:once|one more time|another time|a second time|a third time|please|now|right|here|instead|again|today|quickly|fast|immediately|soon|thanks|thank|and|or|but|not"
    r"|because|since|about|who|that|then|so|i|i'm|i've|my|there|there's|help|hurry|[0-9]+"
    r"|to (?:help|talk|speak|look|come|assist|see|me)|for (?:help|this|me|that)"
    r"|(?:from|at|with) (?:support|your|the support)|in this call|on the (?:phone|line))\b"
)
# "Somebody at my bank", "the support number": a person of somebody else, for sure.
_OTHER = re.compile(
    r" (?:at|of|near|next|behind|outside|in|on|from|number|hotline|line|page|ticket|resources|group|chat"
    r"|website|manual|licen[sc]e|body|voice)\b"
)
# How we tell the caller to ask (the prompt, outage.py, NO_ANSWER). From the speaker of
# the phone, it comes back with other punctuation, or without "say". After "I want", the
# words are the caller's own.
HOW_TO_ASK = re.compile(
    r"(?:\b(?:to get a person|(?:to )?send an alert again)\W+says?\b"
    r"|(?<!want )(?<!like )(?<!need )(?<!wish )(?<!have )(?<!how )(?<!try )(?<!trying )"
    r"\bto (?:get a person|send an alert again)\b)\W+ask for (?:a )?person\b",
    re.IGNORECASE,
)
_FILLER = re.compile(r",?\s*\b(?:um+|uh+|er+|erm|like,)\b,?", re.IGNORECASE)
# Phrases that carry no message of their own. All other words, also in another language,
# are for the LLM. If in doubt, leave a phrase out: then the LLM answers too.
_EMPTY = re.compile(
    r"(?:(?:hey|hi|hello|good (?:morning|afternoon|evening)|assistant|agent|ai|yes|yeah|no|ok|okay"
    r"|please|now|right now|again|so|and|then|just|thanks|thank you|can you|could you|will you"
    r"|once more|once again|one more time|another time|still|yet|(?:nobody|no one)(?: has| is)? (?:came|come|coming|joined|answered|here)"
    r"|would you|why|is there|i'm|a|the|i (?:do not|don't) want to (?:talk|speak)(?: to you)?|not a robot"
    r")(?: |$))*"
)


def _tokens(text: str) -> str:
    return " ".join(re.findall(r"[a-z0-9']+", text.lower().replace("’", "'")))


def _is_empty(words: str) -> bool:
    return _EMPTY.fullmatch(words) is not None


def _has_other_letters(text: str) -> bool:
    return any(ch.isalpha() and not ch.isascii() for ch in text)


def find_wish(text: str, earlier: Earlier = Earlier.NO) -> tuple[Wish, bool]:
    """Does the caller want a person, and are there other words that need an answer?
    ``earlier``: "call them again" is a request only after an alert (``earlier_alert``)."""
    patterns = [_REQUEST, _ALERT_AGAIN]
    if earlier >= Earlier.ALERT:
        patterns.append(_AFTER_ALERT)
    if earlier is Earlier.LAST:
        patterns.append(_JUST_AFTER)
    foreign = _has_other_letters(text)
    text = _FILLER.sub(" ", text.lower().replace("’", "'").replace("say:", "say"))
    text = HOW_TO_ASK.sub(" ", text)
    found, rest = Wish.NO, []
    for clause in re.split(r"[.!?;,:]+", text):
        words = _tokens(clause)
        if _ALONE.fullmatch(words):
            found = Wish.YES
            continue
        if earlier is Earlier.LAST and _BARE_AGAIN.fullmatch(words):
            found = Wish.YES
            continue
        left = words
        for match in (m for p in patterns for m in p.finditer(words)):
            after = words[match.end() :]
            if _BEFORE.search(words[: match.start()]):
                continue
            if not after or _AFTER.match(after):
                found = Wish.YES
                left = left.replace(match[0], " ", 1)
            elif not _OTHER.match(after):
                found = max(found, Wish.ASK)
        rest.append(" ".join(left.split()))
    return found, foreign or not all(map(_is_empty, rest))


# --- the answers ---------------------------------------------------------

QUESTION = "Do you want me to alert a support person?"
NO_ALERT = "Okay, no alert."
ONE_MOMENT = "Okay, one moment please."
NO_ANSWER = "Nobody has joined yet. To send an alert again, say: ask for a person."
UNKNOWN = "I do not know if the alert went out. Please ask again in two minutes."


def _persons(count: int) -> str:
    return "one support person" if count == 1 else f"{count} support persons"


def answer(state: str, people: int) -> str:
    """What the caller hears. Each sentence must be true for the state
    (SupportRequestResult in the backend). Short: about 5 seconds."""
    match state:
        case "alerted":
            return f"I sent an alert to {_persons(people)}. I will tell you if nobody joins."
        case "waiting":
            return f"I already sent an alert to {_persons(people)}. Please wait a little longer."
        case "sending":
            return "The alert is on its way."
        case "nobody_on_duty":
            return "No support person is on duty now, so nobody got an alert."
        case "not_reached":
            return "The alert did not reach anybody. Please ask again in two minutes."
        case "unknown":
            return UNKNOWN
        case "limit":
            return "I cannot send more alerts now. You stay on the waiting list."
        case "joined":
            return "A supporter already joined this call. For another person, please start a new call."
    raise ValueError(f"unknown state of a support request: {state}")


_OWN = re.compile(
    "|".join(
        re.escape(answer(state, 2)).replace("2", "[0-9]+")
        for state in ("alerted", "waiting", "sending", "nobody_on_duty", "not_reached",
                      "unknown", "limit", "joined")
    ).replace(r"[0-9]+\ support\ persons", r"(?:one\ support\ person|[0-9]+\ support\ persons)")
    + "|" + "|".join(map(re.escape, (QUESTION, NO_ALERT, NO_ANSWER, ONE_MOMENT)))
)


def is_own_text(text: str) -> bool:
    """A fixed text of this file or of appointment.py. It is not something that the LLM said."""
    return _OWN.fullmatch(text.strip()) is not None or appointment.is_own_text(text.strip())


class Alert(enum.IntEnum):
    """What really happened in this call."""

    NO = 0
    UNKNOWN = 1  # it can have gone out
    SENT = 2


_NO_ALERT_TEXTS = frozenset({QUESTION, NO_ALERT, ONE_MOMENT})


def earlier_alert(chat_ctx: llm.ChatContext) -> Earlier:
    """What the caller heard about an alert before this turn."""
    last = True
    for item in reversed(chat_ctx.items):
        if isinstance(item, llm.ChatMessage) and item.role == "assistant":
            text = (item.text_content or "").strip()
            if text == appointment.OFFER or (_OWN.fullmatch(text) and text not in _NO_ALERT_TEXTS):
                return Earlier.LAST if last else Earlier.ALERT
            last = last and HOW_TO_ASK.search(text) is not None
    return Earlier.NO


# "I sent an alert to ...", "I already sent an alert to ...", "Nobody has joined yet."
_WENT_OUT = re.compile(r"I (?:already )?sent an alert to|" + re.escape(NO_ANSWER))


def alert_went_out(chat_ctx: llm.ChatContext) -> bool:
    """Did the caller hear that an alert really went out in this call?"""
    return any(
        isinstance(item, llm.ChatMessage)
        and item.role == "assistant"
        and is_own_text(text := item.text_content or "")
        and _WENT_OUT.search(text) is not None
        for item in chat_ctx.items
    )


def has_unanswered(chat_ctx: llm.ChatContext) -> bool:
    """Did the caller say something before this turn that nobody answered? An answer that
    the caller stopped counts from its first complete sentence: the advice is there."""
    for item in reversed(chat_ctx.items):
        if not isinstance(item, llm.ChatMessage) or item.role not in ("user", "assistant"):
            continue
        if time.time() - item.created_at > UNANSWERED_SECONDS:
            return False
        text = item.text_content or ""
        if item.role == "assistant":
            stopped = item.interrupted and not re.search(r"[.!?]", text)
            if not stopped and not is_own_text(text):
                return False
        elif not text.startswith("[SUPPORT]") and find_wish(text)[1]:
            return True
    return False


_SAY_YES = frozenset({"yes", "yeah", "yep", "sure", "ok", "okay", "please", "correct"})
_SAY_NO = frozenset({"no", "nope", "not", "don't", "never"})


class PersonRequest:
    def __init__(
        self,
        *,
        state: SessionState,
        session: AgentSession,
        room: rtc.Room,
        say: Callable[[str], Awaitable[object]],
        remember: Callable[[str], Awaitable[object]],
        on_error: Callable[[BaseException], None],
        end_question_open: Callable[[], bool] = lambda: False,
        unanswered: Callable[[], bool] = lambda: False,
        earlier: Callable[[], Earlier] = lambda: Earlier.NO,
        offered: Callable[[str], tuple[bool, bool]] = lambda _: (False, False),
        after_emergency: Callable[[], bool] = lambda: False,
        risk_open: Callable[[], bool] = lambda: False,
    ) -> None:
        self._state = state
        self._session = session
        self._room = room
        self._say = say
        self._remember = remember
        self._on_error = on_error
        self._end_question_open = end_question_open
        self._unanswered = unanswered
        self._earlier = earlier
        # Is this a yes to the person of plan.RISK_QUESTION, and are there more words? (#2906)
        self._offered = offered
        self.appointment: Appointment | None = None  # main.py sets it when the setting is on
        self._after_emergency = after_emergency
        self._risk_open = risk_open
        self._asking: asyncio.Task | None = None
        self._more = False  # the alert waits: the caller can say more than "yes"
        self._record: Callable[[], None] | None = None  # the wish, not stored yet
        self._timer: asyncio.Task | None = None
        self._speech: asyncio.Task | None = None
        self._tasks: set[asyncio.Task] = set()
        self._last_button = ""
        self._confirm_until = 0.0
        self.alert = Alert.NO if state.support_alerted_at is None else Alert.SENT
        self._result_waits = False
        self._answers = 0  # texts of the agent so far

    def attach(self) -> None:
        # The caller used the button in the app: the backend tells the result here.
        self._room.on("room_metadata_changed", self._on_metadata)
        self._room.on("participant_connected", self._on_connect)
        self._session.on("conversation_item_added", self._on_item)
        alerted = self._state.support_alerted_at
        if alerted is not None:  # the agent started again during the wait
            left = ANSWER_SECONDS - (datetime.now(UTC) - alerted).total_seconds()
            if left > -RESTART_SECONDS:
                self._start_timer(max(left, 0))

    def wants(self, text: str) -> bool:
        """A clear request for a person, also with other words around it."""
        return self._state.mode is not AgentMode.ASSISTED and (
            find_wish(text, self._earlier())[0] is Wish.YES
        )

    def is_open(self, text: str) -> bool:
        """Does a result come after the answer to these words? Also for "yes" to our
        question. Without a side effect."""
        if self._state.mode is AgentMode.ASSISTED or self._supporter_here():
            return False
        asking = self._asking is not None and not self._asking.done()
        waits = self._result_waits and self._speech is not None and not self._speech.done()
        return asking or waits or self._wish(text)[0] is Wish.YES

    def claims(self, text: str) -> bool:
        """True if these words need no answer of the LLM. While a supporter is in the
        call, the caller speaks with that person. Without a side effect."""
        if self._state.mode is AgentMode.ASSISTED:
            return False
        if self.appointment is not None and self.appointment.takes(text):
            return True
        wish, more = self._wish(text)
        return wish is not None and not more and not self._unanswered()

    def _wish(self, text: str) -> tuple[Wish | None, bool]:
        """The wish, or None if the words have nothing to do with it."""
        wish, more = find_wish(text, self._earlier())
        if wish is Wish.YES:
            return wish, more
        if time.monotonic() < self._confirm_until and not self._end_question_open():
            first, _, rest = _tokens(text).partition(" ")
            others = _has_other_letters(text) or not _is_empty(rest)
            if first in _SAY_NO:
                return Wish.NO, others
            if first in _SAY_YES:
                return Wish.YES, others
        yes, others = self._offered(text)
        if yes:
            return Wish.YES, others
        return (wish, True) if wish is Wish.ASK else (None, True)

    def on_turn(self, text: str, says: str = "", record: Callable[[], None] = lambda: None) -> bool:
        """The turn of the caller is complete. True: the LLM must not answer it. ``says``:
        the answer to a risky question (plan.Risk). ``record`` stores a wish for a person."""
        if self._state.mode is AgentMode.ASSISTED:
            return False
        if self.appointment is not None and self.appointment.on_turn(text):
            return True
        if self._more and says in ("yes", "no", "repeat"):  # "Yes." "I accept sole ..."
            self._more, self._record = False, None
            for task in (self._asking, self._speech):
                if task is not None:
                    task.cancel()
            self._asking = None
        wish, more = self._wish(text)
        confirming = time.monotonic() < self._confirm_until
        self._confirm_until = 0.0
        if wish is None:
            return False
        more = more or self._unanswered()
        llm_first = more and self._state.ai_enabled
        if wish is Wish.YES:
            if self._asking is None or self._asking.done():
                self._more, self._record = says == "maybe", record
                self._asking = self._spawn(self._ask(after_answer=llm_first))
            elif says != "maybe":
                self._more = False  # a clear wish: do not wait
        elif wish is Wish.ASK:
            self.tell(QUESTION, after_answer=llm_first)
        elif confirming and not more:
            self.tell(NO_ALERT)
        return not more

    def _store_wish(self) -> None:
        record, self._record = self._record, None
        if record is not None:
            record()

    async def aclose(self) -> None:
        self._store_wish()  # the call ended during the wait
        last = self.appointment.aclose() if self.appointment is not None else None
        self._room.off("room_metadata_changed", self._on_metadata)
        self._room.off("participant_connected", self._on_connect)
        self._session.off("conversation_item_added", self._on_item)
        for task in list(self._tasks):
            task.cancel()
        if last is not None:
            await last

    def _on_item(self, ev) -> None:
        if getattr(ev.item, "role", None) == "assistant":
            self._answers += 1

    def _on_connect(self, p: rtc.RemoteParticipant) -> None:
        """A supporter is here: the wait is over, and the notice comes first."""
        if p.identity.startswith("support-"):
            if self.appointment is not None:
                self.appointment.close()
            for task in (self._timer, self._speech):
                if task is not None:
                    task.cancel()

    def _supporter_here(self) -> bool:
        return any(i.startswith("support-") for i in self._room.remote_participants)

    def _on_metadata(self, _old: str, raw: str) -> None:
        try:
            request = json.loads(raw).get("support_request")
            if request is None or request["source"] != "button":
                return  # the answer to a request by voice comes from _ask
            at = request["at"]
            if at <= self._last_button:
                return
            self._last_button = at
            self._result(request, gate=True)
        except (ValueError, KeyError, TypeError, AttributeError):
            logger.warning("bad support request in the room metadata")

    def _spawn(self, coro) -> asyncio.Task:
        async def guarded() -> None:
            try:
                await coro
            except Exception as exc:
                logger.exception("support request failed")
                self._on_error(exc)

        task = asyncio.create_task(guarded())
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)
        return task

    async def _wait_for_more(self) -> None:
        """After only "yes". A short text tells the caller that we are still here."""
        start = time.monotonic()
        until, told = start + MORE_SECONDS, False
        while self._more and (now := time.monotonic()) < min(until, start + MORE_MAX_SECONDS):
            if self._session.user_state == "speaking":
                until = now + MORE_AFTER_SPEECH_SECONDS
            elif not told and now - start >= ONE_MOMENT_SECONDS:
                told = True
                self.tell(ONE_MOMENT)
            await asyncio.sleep(0.05)
        self._more = False

    async def _ask(self, *, after_answer: bool) -> None:
        waited = self._more
        if waited:
            await self._wait_for_more()
        self._store_wish()
        if waited and self._supporter_here():
            return
        logger.info("the caller asks for a person")
        before = self._answers
        try:
            self._result(await self._state.request_support(), after=before if after_answer else None)
        except Exception:
            # The server can have sent it, also if its answer got lost.
            self.alert = max(self.alert, Alert.UNKNOWN)
            self.tell(UNKNOWN, after=before if after_answer else None)
            raise

    # Two places know that no person comes, and offer an appointment (#2909): ``_result`` with
    # "nobody_on_duty" or "not_reached", and ``_no_answer`` (nobody joined in time).
    def _result(self, result: dict, *, gate: bool = False, after: int | None = None) -> None:
        text = answer(result["state"], result["people"])
        if result["state"] in ("alerted", "waiting"):
            self.alert = Alert.SENT
        elif result["state"] in ("unknown", "sending"):
            self.alert = max(self.alert, Alert.UNKNOWN)
        if result["state"] not in ("waiting", "sending"):  # these are about the old alert
            self._stop_timer()
        if result["state"] == "alerted" and not self._supporter_here():
            self._start_timer(result["answer_seconds"])
        if self.appointment is not None:
            if result["state"] not in ("nobody_on_duty", "not_reached"):
                self.appointment.close()  # a new alert, for example by the button
            elif self.appointment.busy:
                return
            else:
                self.tell(appointment.OFFER, gate=gate, after=after, no_offer=text)
                return
        self.tell(text, gate=gate, after=after)

    def tell(
        self,
        text: str,
        *,
        gate: bool = False,
        after_answer: bool = False,
        after: int | None = None,
        no_offer: str = "",
    ) -> None:
        """Say ``text`` in place of an older text of this class.

        ``gate``: wait until nobody speaks. ``after``: wait also for the answer of the
        LLM, which is a text of the agent after this count. ``no_offer``: the text in place
        of the offer of an appointment when the caller told about an emergency.
        """
        if after_answer:
            after = self._answers
        if self._speech is not None:
            self._speech.cancel()
        self._result_waits = text == appointment.OFFER or not (
            text in _NO_ALERT_TEXTS or appointment.is_own_text(text)
        )
        self._speech = self._spawn(self._speak(text, gate or after is not None, after, no_offer))

    async def _speak(self, text: str, gate: bool, after: int | None, no_offer: str) -> None:
        if gate and not await self._quiet(after):
            logger.info("a text about the support request was left out")
            return
        if self._supporter_here():
            return
        if text == QUESTION and self._end_question_open():
            return  # the "yes" to that question must not be for this one, or the reverse
        if text == QUESTION:
            self._confirm_until = time.monotonic() + CONFIRM_SECONDS
        # The LLM answered other words. After an emergency or a new question of ours, the dialog
        # does not go on.
        again = after is not None and appointment.is_own_text(text) and text != appointment.OFFER
        if again and (self._after_emergency() or self._risk_open()):
            if self.appointment is not None:
                self.appointment.close()
            return
        if no_offer and (self._after_emergency() or self._end_question_open() or self.appointment is None):
            text = no_offer
        elif no_offer:
            self.appointment.open()
        # Before the speech. The SDK stores an interrupted text after the words that
        # interrupted it: the LLM would think that it answered them already.
        await self._remember(text)
        await self._say(text)
        if text == QUESTION and self._confirm_until:
            self._confirm_until = time.monotonic() + CONFIRM_SECONDS

    async def _quiet(self, after: int | None) -> bool:
        """Wait for a moment when nobody speaks and no answer is on its way."""
        start = time.monotonic()
        quiet_since = None
        while (now := time.monotonic()) - start < QUIET_MAX_SECONDS:
            # Without an answer for a long time, the LLM is possibly down.
            answered = after is None or self._answers > after or now - start > LLM_SECONDS
            busy = self._session.agent_state in ("thinking", "speaking")
            if answered and not busy and self._session.user_state != "speaking":
                quiet_since = quiet_since or now
                if now - quiet_since >= QUIET_SECONDS:
                    return True
            else:
                quiet_since = None
            await asyncio.sleep(0.05)
        return False

    def _stop_timer(self) -> None:
        if self._timer is not None:
            self._timer.cancel()

    def _start_timer(self, seconds: float) -> None:
        self._stop_timer()
        self._timer = self._spawn(self._no_answer(seconds))

    async def _no_answer(self, seconds: float) -> None:
        await asyncio.sleep(seconds)
        # Say it when the caller is back, and never in place of a newer text.
        while self._state.caller_identity not in self._room.remote_participants or any(
            task is not None and not task.done() for task in (self._asking, self._speech)
        ):
            await asyncio.sleep(WAIT_SECONDS)
        if self.appointment is None:
            self.tell(NO_ANSWER, gate=True)
        elif not self.appointment.busy:
            self.tell(appointment.OFFER, gate=True, no_offer=NO_ANSWER)
