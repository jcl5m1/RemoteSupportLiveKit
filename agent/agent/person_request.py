"""The caller asks for a person: alert the supporters on duty (#2666).

This is fixed text, not LLM output. An LLM can say that it connects somebody when it
does not. Here the backend answers what really happened, and the caller hears that.
It also works with the AI off and while the LLM is down.

The rules find clear requests only. For all other words the prompt (prompts.py) lets
the LLM say the sentence that always works: "ask for a person".
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime

from livekit import rtc

from .state import AgentMode, SessionState

logger = logging.getLogger("support-agent.person")

# Used only after a restart of the agent; else the backend says it.
ANSWER_SECONDS = 120.0

# --- the words of the caller --------------------------------------------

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
# Another person than ours: "somebody at my bank", "the support number".
_OTHER = (
    r"(?! (?:at|of|near|next|behind|outside|in|on|number|hotline|line|page|ticket|resources|group|chat|website)\b"
    r"(?! (?:the (?:phone|line)|support|your|this call))| from (?!support|your|the support))"
)
_REQUEST = re.compile(
    rf"(?:\b|^)(?:(?:{_WANT} |^)(?:talk|speak|chat) (?:to|with) {_A}{_ANYONE}"
    rf"|(?:connect|transfer|hand|pass|put) me (?:over |through |on )?(?:to |with ){_A}{_ANYONE}"
    rf"|(?:ask|asking) for {_A}{_ANYONE}"
    rf"|(?:get|give|find|send|bring|call|alert|notify|page|contact|reach)(?: me| in)? {_A}{_CLEAR}"
    r"|(?:call|alert|notify|contact|get) (?:the |your )?(?:support|customer service)(?: team| staff)?"
    rf"|(?:i (?:really |just |still )?(?:want|need|would like|prefer)|i'd (?:like|prefer|rather have)) {_A}{_CLEAR}"
    rf"|{_ANYONE} (?:that |who )?i (?:can|could) (?:talk|speak) (?:to|with))\b{_OTHER}"
)
_ALONE = re.compile(
    rf"{_A}(?:{_KIND}+(?:person|human|agent|operator|representative)|operator|representative"
    r"|(?:person|human|agent)(?= please))(?: please| now)*"
)
# The words before give another meaning: "do not call support", "if I want to
# talk to a person". "Say" is the agent's own voice from the speaker of the phone.
_BEFORE = re.compile(
    r"(?:\b(?:don't|dont|do not|not|never|no need to|if|when|unless|did you|have you|did i|he|she|they"
    r"|told me to|said|says|say)(?: \w+){0,1}) ?$"
)
_FILLER = re.compile(r",?\s*\b(?:um+|uh+|er+|erm|like,)\b,?", re.IGNORECASE)


def wants_person(text: str) -> bool:
    text = _FILLER.sub(" ", text.lower().replace("’", "'").replace("say:", "say"))
    for clause in re.split(r"[.!?;,:]+", text):
        words = " ".join(re.findall(r"[a-z']+", clause))
        if _ALONE.fullmatch(words):
            return True
        for match in _REQUEST.finditer(words):
            if not _BEFORE.search(words[: match.start()]):
                return True
    return False


# --- the answers ---------------------------------------------------------

AGAIN = "To send an alert again, say: ask for a person."
NO_ANSWER = f"Nobody has answered yet. You stay on the waiting list. {AGAIN}"
FAILED = "I could not send the alert, because our server did not answer. Please ask again in a moment."


def _persons(count: int) -> str:
    return "one support person" if count == 1 else f"{count} support persons"


def answer(state: str, people: int) -> str:
    """What the caller hears. Each sentence must be true for the state
    (SupportRequestResult in the backend)."""
    match state:
        case "alerted":
            return (
                f"I sent an alert to {_persons(people)}. I will tell you when somebody joins, "
                "or if nobody answers. You can go on talking to me."
            )
        case "waiting":
            return (
                f"I already sent an alert to {_persons(people)}, and nobody has joined yet. "
                "Please wait a little longer."
            )
        case "nobody_on_duty":
            return (
                "No support person is on duty now, so nobody got an alert. You are on the waiting "
                "list, but I do not know if somebody will see it. You can also give the join code "
                "of this call to a person you know."
            )
        case "not_reached":
            return (
                "The alert did not reach any support person. You are on the waiting list. "
                "Please ask again in a few minutes."
            )
        case "limit":
            return "I cannot send more alerts now. You stay on the waiting list."
        case "joined":
            return (
                "A supporter already joined this call, and nobody else can join it. If that person "
                "does not come back, please end this call and start a new one."
            )
    raise ValueError(f"unknown state of a support request: {state}")


class PersonRequest:
    def __init__(
        self,
        *,
        state: SessionState,
        room: rtc.Room,
        say: Callable[[str], Awaitable[object]],
        on_error: Callable[[BaseException], None],
    ) -> None:
        self._state = state
        self._room = room
        self._say = say
        self._on_error = on_error
        self._asking: asyncio.Task | None = None
        self._timer: asyncio.Task | None = None
        self._tasks: set[asyncio.Task] = set()
        self._last_button = ""

    def attach(self) -> None:
        # The caller used the button in the app: the backend tells the result here.
        self._room.on("room_metadata_changed", self._on_metadata)
        alerted = self._state.support_alerted_at
        if alerted is not None:  # the agent started again during the wait
            left = ANSWER_SECONDS - (datetime.now(UTC) - alerted).total_seconds()
            if left > 0:
                self._start_timer(left)

    def claims(self, text: str) -> bool:
        """These words are for this class: do not send them to the LLM. While a
        supporter is in the call, the caller speaks with that person."""
        return self._state.mode is not AgentMode.ASSISTED and wants_person(text)

    def on_turn(self, text: str) -> bool:
        if not self.claims(text):
            return False
        if self._asking is None or self._asking.done():
            self._asking = self._spawn(self._ask())
        return True

    async def aclose(self) -> None:
        self._room.off("room_metadata_changed", self._on_metadata)
        for task in list(self._tasks):
            task.cancel()

    def _on_metadata(self, _old: str, raw: str) -> None:
        try:
            request = json.loads(raw).get("support_request")
            if request is None or request["source"] != "button":
                return  # the answer to a request by voice comes from _ask
            at, args = request["at"], (request["state"], request["people"], request["answer_seconds"])
        except (ValueError, KeyError, TypeError, AttributeError):
            logger.warning("bad support request in the room metadata")
            return
        if at > self._last_button:
            self._last_button = at
            self._spawn(self._tell(*args))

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

    async def _ask(self) -> None:
        logger.info("the caller asks for a person")
        try:
            result = await self._state.request_support()
            args = result["state"], result["people"], result["answer_seconds"]
            answer(*args[:2])
        except Exception:
            await self._say(FAILED)
            raise
        await self._tell(*args)

    async def _tell(self, state: str, people: int, answer_seconds: float) -> None:
        text = answer(state, people)
        if state == "alerted":
            self._start_timer(answer_seconds)
        await self._say(text)

    def _start_timer(self, seconds: float) -> None:
        if self._timer is not None:
            self._timer.cancel()
        self._timer = self._spawn(self._no_answer(seconds))

    async def _no_answer(self, seconds: float) -> None:
        await asyncio.sleep(seconds)
        people = self._room.remote_participants
        if self._state.caller_identity in people and not any(
            i.startswith("support-") for i in people
        ):
            await self._say(NO_ANSWER)
