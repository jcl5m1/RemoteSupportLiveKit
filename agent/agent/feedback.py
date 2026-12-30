"""Spoken feedback (#2617): the caller says "feedback" and leaves a comment.

    caller: "Feedback."
    agent:  "You can leave feedback now. ..."       LISTEN
    caller: "The answers are too slow."
    agent:  "Thank you. Your feedback is saved."

    caller: "Feedback, the answers are too slow."
    agent:  "Your feedback is saved. Anything else?"  MORE (one time)

Rules:

* **Fixed rules, no LLM.** ``match_feedback`` decides from the final transcript
  of a caller turn, and every prompt is a fixed text. Support speech never comes
  here (SupportTranscriber).
* **Voice only.** Callers are blind. The agent says each result aloud, and says
  "saved" only after the backend confirmed the save.
* **It also works with the AI off.** The agent then turns its audio on for the
  fixed prompts only.
* **Nothing is lost.** A comment that is open when the caller leaves is saved as
  ``partial``. A save that failed is tried again until the job ends.
"""

from __future__ import annotations

import asyncio
import enum
import logging
import re
from collections.abc import Coroutine
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

import httpx
from ulid import ULID

from . import outage
from .person_request import Wish, find_wish
from .state import AgentMode, SessionState

logger = logging.getLogger("support-agent.feedback")

# --- matching ---------------------------------------------------------------


class Match(enum.Enum):
    NO = "no"
    MAYBE = "maybe"  # ask "Do you want to leave feedback?"
    YES = "yes"


_FB = r"feed[ -]?back"
_LEAD = (
    r"(?:(?:um+|uh+|er|oh|ok|okay|so|well|and|yes|yeah|please|hey|hi|hello|excuse me|actually"
    r"|assistant|agent|ai)[\s,.!]+)*"
)
_SOME = r"(?:(?:you|some|a|my|a bit of|a little|quick|more)\s+)*"
_GIVE = r"(?:give|leave|share|send|submit|record|add|make|provide)"
_WISH = (
    r"(?:(?:i|we)\s+(?:want|wanted|need|wish|would like)|(?:i|we)['’]?d like|let me"
    r"|(?:can|could|may)\s+(?:i|we))"
)
_INTENT = (
    rf"(?:(?:{_WISH}(?:\s+to)?(?:\s+please)?\s+)?{_GIVE}\s+{_SOME}"
    rf"|(?:i|we)(?:['’]ve got|\s+have(?:\s+got)?)\s+{_SOME})"
)
# "I want feedback" can also mean "tell me how I did".
_WANT_RE = re.compile(rf"^{_LEAD}{_WISH}\s+{_SOME}{_FB}[\s.!]*$", re.IGNORECASE)
_BARE_RE = re.compile(rf"^{_LEAD}{_FB}(?:[\s,.!]+{_FB})*(?P<rest>.*)$", re.IGNORECASE | re.DOTALL)
_INTENT_RE = re.compile(rf"^{_LEAD}{_INTENT}{_FB}(?P<rest>.*)$", re.IGNORECASE | re.DOTALL)
_ASK_HOW_RE = re.compile(
    rf"\b(?:how|where)\s+(?:do|can|could|should)\s+(?:i|we)\s+{_GIVE}\s+{_SOME}{_FB}\b", re.IGNORECASE
)
_POLITE_END_RE = re.compile(r"^(?:\s*,?\s*(?:please|now|then|thanks|thank you))*[\s.,!?]*$", re.IGNORECASE)
# "feedback, <comment>": the pause that the speech-to-text wrote down.
_COMMENT_RE = re.compile(r"^\s*(?:[,.;:!]|\s[-–—])\s*(?P<comment>\w.*)$", re.DOTALL)
# Talk about feedback, or the squeal of a loudspeaker. Never a request.
_ABOUT_RE = re.compile(
    r"^\s*(?:from|is|was|were|are|isn['’]?t|has|had|keeps?|comes?|came|when|loop|noise|sound)\b",
    re.IGNORECASE,
)
_AUDIO_RE = re.compile(
    r"\b(?:noise|loop|microphone|mic|speakers?|loudspeaker|echo|squeal\w*|whistl\w*|hum)\b", re.IGNORECASE
)
# "feedback form", "feedback this week was good".
_NOUN_RE = re.compile(
    r"^\s*(?:forms?|buttons?|surveys?|box|boxes|emails?|pages?|links?|scores?|sessions?|requests?"
    r"|(?:this|last|next)\s+(?:week|month|year|time|morning))\b",
    re.IGNORECASE,
)
# "feedback I got from the shop was bad": the words describe the feedback.
_RELATIVE_RE = re.compile(
    r"^\s*(?:i|we|you|he|she|they|people|(?:the|my|our|your|their|his|her|a|an)\s+\w+(?:\s+\w+)?)"
    r"\s+(?:(?:have|had|has|just|always|never)\s+)?"
    r"(?:got|gets?|gave|gives?|given|received?|sent|wrote|left|heard)"
    r"(?:\s+(?:me|us|him|her|them|you))?"
    r"(?:\s+(?:from|by|on|about|for|in|at|after)(?:\s+\w+){1,4}?"
    r"|\s+(?:yesterday|today|earlier|last\s+\w+))*"
    r"(?:[\s.!?]*$|\s+(?:is|was|are|were|has|had|will|would|made|makes|helped|helps|came|seems?"
    r"|seemed|looks?|looked|sounds?|sounded)\b)",
    re.IGNORECASE,
)
# "feedback the answer was too slow": speech-to-text often writes no comma. A new
# sentence starts after the word. Not "that": "feedback that helps is good".
_STATEMENT_RE = re.compile(
    r"^\s+(?:(?:the|this|these|those|your|my|our|it|it['’]s|you|you['’]re|i|i['’]m|we|they|there"
    r"|there['’]s|a|an)(?:\s+\S+){2,}|(?:too|very|really|please)\s+\S.*)$",
    re.IGNORECASE | re.DOTALL,
)
# "I have feedback" about a third party, not about this call.
_TO_OTHERS_RE = re.compile(r"^\s*(?:to|for|with)\s+(?!you\b|this\b|the (?:app|assistant)\b)", re.IGNORECASE)


def match_feedback(text: str) -> tuple[Match, str]:
    """``(match, words after "feedback")`` for one final caller turn.

    YES if the whole turn asks for it, or a comment follows the word: after a
    pause, or as a new sentence. MAYBE if the turn starts like a request and goes
    on in another way. A sentence that only contains the word is NO.
    """
    text = text.strip()
    if _ASK_HOW_RE.search(text) or _WANT_RE.match(text):
        return Match.MAYBE, ""
    bare = _BARE_RE.match(text)
    found = bare or _INTENT_RE.match(text)
    if found is None:
        return Match.NO, ""
    rest = found["rest"]
    if rest[:1].isalnum():  # "feedbacks"
        return Match.NO, ""
    if _POLITE_END_RE.match(rest):
        return Match.YES, ""
    if comment := _COMMENT_RE.match(rest):
        words = comment["comment"].strip()
        # "Feedback, is that possible?" is not a comment to store unasked.
        return (Match.MAYBE if words.endswith("?") else Match.YES), words
    if _NOUN_RE.match(rest) or _RELATIVE_RE.match(rest):
        return Match.NO, ""
    if _STATEMENT_RE.match(rest) and not rest.rstrip().endswith("?"):
        return Match.YES, rest.strip()
    if _ABOUT_RE.match(rest) or _AUDIO_RE.search(rest) or _TO_OTHERS_RE.match(rest):
        return Match.NO, ""
    return Match.MAYBE, rest.strip() if bare else ""


def _phrases(*options: str) -> re.Pattern[str]:
    return re.compile(rf"^{_LEAD}(?:{'|'.join(options)})(?:\s*,?\s*(?:thanks|thank you|please))*$")


_DONE = (
    r"(?:i am|i['’]?m|we are|we['’]?re)?\s*(?:done|finished)",
    r"that(?:['’]?s| is| was) (?:all|it|everything)",
    r"end(?: of)?(?: the| my)? feedback",
)
_DONE_RE = _phrases(*_DONE)
_DONE_TAIL_RE = re.compile(r"[\s,.!]+that(?:['’]?s| is) (?:all|it|everything)[\s.!]*$", re.IGNORECASE)
_CANCEL = r"cancel(?: that| it| this| (?:the |my )?feedback)?"
_CANCEL_RE = _phrases(_CANCEL, "stop", "never ?mind", "forget (?:it|that)")
_WITHDRAW_RE = _phrases(_CANCEL, r"delete(?: that| it| this| (?:the |my )?feedback)")
_NO_RE = _phrases(
    r"no(?:pe)?(?:[\s,]+(?:no|nope|nothing(?: else)?|not (?:now|really)|i (?:do not|don['’]?t)"
    rf"|{'|'.join(_DONE)}))?",
    r"nothing(?: else| more)?",
    "not now",
    *_DONE,
)
_YES_RE = re.compile(
    r"^(?:yes|yeah|yep|yup|sure|ok|okay|please|correct|right|i do|of course)\b[\s,.!]*"
    r"(?:(?:please|i do|i want to|i would|sure)\b[\s,.!]*)*(?P<rest>.*)$",
    re.IGNORECASE | re.DOTALL,
)


def _plain(text: str) -> str:
    return re.sub(r"\s+", " ", re.sub(r"[.!?,;:]+(?=\s|$)", "", text)).strip().lower()


# --- backend ----------------------------------------------------------------


@dataclass
class FeedbackItem:
    """One feedback. The id is ours, so a retry or a longer text is the same row."""

    start_ms: int
    occurred_at: datetime
    last_question: str | None
    last_answer: str | None
    agent_mode: str
    ai_enabled: bool
    client_feedback_id: str = field(default_factory=lambda: str(ULID()))
    parts: list[str] = field(default_factory=list)
    end_ms: int | None = None
    partial: bool = False

    def payload(self) -> dict[str, Any]:
        return {
            "comment": " ".join(self.parts)[:MAX_COMMENT_CHARS],
            "status": "partial" if self.partial else "complete",
            "start_ms": self.start_ms,
            "end_ms": self.end_ms,
            "occurred_at": self.occurred_at.isoformat(),
            "last_question": self.last_question,
            "last_answer": self.last_answer,
            "agent_mode": self.agent_mode,
            "ai_enabled": self.ai_enabled,
        }


MAX_COMMENT_CHARS = 8000
MAX_CONTEXT_CHARS = 4000
# For the transcript of the last words after the caller left.
LAST_WORDS_SECONDS = 15.0
CLOSE_SECONDS = 5.0


class FeedbackStore:
    """PUT to the backend, with quick retries first and slow ones after that."""

    QUICK_WAITS = (0.5, 1.5)
    SLOW_WAIT = 15.0
    TIMEOUT = 2.5

    def __init__(self, state: SessionState) -> None:
        self._state = state
        self._unsaved: dict[str, FeedbackItem] = {}
        self._retry: asyncio.Task | None = None
        self._lock = asyncio.Lock()  # a delete must not pass a save

    async def _request(self, method: str, client_feedback_id: str, **kw: Any) -> bool:
        if self._state._http is None:
            return False
        url = f"/v1/sessions/{self._state.session_id}/feedback/{client_feedback_id}"
        try:
            r = await self._state._http.request(method, url, timeout=self.TIMEOUT, **kw)
            r.raise_for_status()
        except httpx.HTTPError as exc:
            # The type only: a message can hold the comment.
            logger.warning("feedback %s failed: %s", method, type(exc).__name__)
            return False
        return True

    def add(self, item: FeedbackItem) -> None:
        """Save it in the next flush."""
        self._unsaved[item.client_feedback_id] = item

    async def _put_unsaved(self, item: FeedbackItem) -> bool:
        async with self._lock:
            return await self._put_locked(item)

    async def _put_locked(self, item: FeedbackItem) -> bool:
        if item.client_feedback_id not in self._unsaved:
            return True  # saved by another task, or deleted
        sent = item.payload()
        if not await self._request("PUT", item.client_feedback_id, json=sent):
            return False
        # Words that came during the request need one more PUT.
        if item.payload() == sent:
            self._unsaved.pop(item.client_feedback_id, None)
        return True

    async def save(self, item: FeedbackItem) -> bool:
        """True when the backend has it. If not, retries go on in the background."""
        self.add(item)
        for wait in (0.0, *self.QUICK_WAITS):
            await asyncio.sleep(wait)
            if await self._put_unsaved(item):
                return True
        logger.error("feedback not saved yet: session=%s", self._state.session_id)
        if self._retry is None or self._retry.done():
            self._retry = asyncio.create_task(self._retry_loop())
        return False

    async def delete(self, item: FeedbackItem) -> bool:
        self._unsaved.pop(item.client_feedback_id, None)
        for wait in (0.0, *self.QUICK_WAITS):
            await asyncio.sleep(wait)
            async with self._lock:
                if await self._request("DELETE", item.client_feedback_id):
                    return True
        return False

    async def _flush(self) -> None:
        for item in list(self._unsaved.values()):
            if await self._put_unsaved(item):
                logger.info("feedback saved after a retry: session=%s", self._state.session_id)

    async def _retry_loop(self) -> None:
        while self._unsaved:
            await asyncio.sleep(self.SLOW_WAIT)
            await self._flush()

    async def aclose(self) -> None:
        if self._retry is not None:
            self._retry.cancel()
        await self._flush()
        if self._unsaved:
            logger.error(
                "feedback lost: session=%s count=%d (the transcript has the words)",
                self._state.session_id,
                len(self._unsaved),
            )


# --- dialog -----------------------------------------------------------------

ASK = "You can leave feedback now. Say your comment, then stop talking. To stop, say cancel."
ASK_SHORT = "You can leave feedback now."  # a supporter is in the call
ASK_AGAIN = "I did not hear a comment. Please say your feedback now, or say cancel."
CONFIRM = "Do you want to leave feedback?"
SAVED = "Thank you. Your feedback is saved."
SAVED_MORE = "Your feedback is saved. Anything else?"
NOT_SAVED = "I could not save your feedback now. I will try again."
NOTHING_SAVED = "No feedback is saved. We can go on."
CANCELLED = "Cancelled. No feedback is saved."
DELETED = "Your feedback is deleted."
NOT_DELETED = "I could not delete your feedback. Please ask the support team to delete it."
GO_ON = "Thank you. We can go on."
CLOSING_PROMPTS = frozenset(
    {SAVED, NOT_SAVED, NOTHING_SAVED, CANCELLED, DELETED, NOT_DELETED, GO_ON}
)
PROMPTS = CLOSING_PROMPTS | {ASK, ASK_SHORT, ASK_AGAIN, CONFIRM, SAVED_MORE}


# "The picture is freezing" is a usual comment. outage.py reads it as a cold person.
_PICTURE_FREEZES = re.compile(
    r"\b(app|picture|video|image|camera|screen|call|connection|voice|sound)\b[^.!?]{0,20}\bfreez\w+",
    re.IGNORECASE,
)


def _is_danger(text: str) -> bool:
    return outage.advice(_PICTURE_FREEZES.sub("-", text)) is not None


class Phase(enum.Enum):
    IDLE = "idle"
    CONFIRM = "confirm"
    LISTEN = "listen"
    MORE = "more"
    SAVING = "saving"


@dataclass
class _Left:
    """The dialog at the moment when the caller left."""

    phase: Phase
    item: FeedbackItem | None
    parts: list[str]


class FeedbackFlow:
    """The dialog. ``on_turn`` gets every final caller turn before the LLM does."""

    def __init__(
        self, *, session: Any, state: SessionState, sink: Any, settings: Any, store: Any = None
    ) -> None:
        self._session = session
        self._state = state
        self._sink = sink
        self._settings = settings
        self._store = store or FeedbackStore(state)
        self._phase = Phase.IDLE
        self._item: FeedbackItem | None = None
        self._original = ""  # the turn behind an uncertain match
        self._no_feedback = ""  # such a turn, after the caller said no
        self._asked_again = False
        self._new_words_from = 0  # the parts before this index are saved
        self._deadline = 0.0
        self._speaking = False
        self._turn_due = False  # the caller spoke; the transcript is not here yet
        self._step = 0  # increases on each change, so an old prompt sets no timer
        self._timer: asyncio.TimerHandle | None = None
        self._tasks: set[asyncio.Task] = set()
        # Words that speech-to-text wrote and that are not in a turn yet.
        self._finals: list[str] = []
        self._interim = ""
        self._words_due = False  # the caller spoke, and no final transcript came
        self._left: _Left | None = None
        self._last_words: asyncio.Task | None = None
        self._last_question: str | None = None
        self._last_answer: str | None = None

    @property
    def active(self) -> bool:
        return self._phase is not Phase.IDLE

    # Inputs ----------------------------------------------------------------

    def attach(self) -> None:
        @self._session.on("user_state_changed")
        def _on_user_state(ev: Any) -> None:
            self.on_user_state(ev.new_state)

        @self._session.on("user_input_transcribed")
        def _on_transcript(ev: Any) -> None:
            self.on_transcript(ev.transcript or "", ev.is_final)

    def note_answer(self, text: str) -> None:
        """The newest reply of the AI, stored with the feedback."""
        self._last_answer = text[:MAX_CONTEXT_CHARS]

    def on_user_state(self, new_state: str) -> None:
        was_speaking, self._speaking = self._speaking, new_state == "speaking"
        if self._speaking and not was_speaking:
            self._words_due = True
        if not self.active or self._speaking == was_speaking:
            return
        if self._speaking:
            self._turn_due = True
            self._stop_timer()
        else:
            self._start_timer()

    def on_transcript(self, text: str, is_final: bool) -> None:
        text = text.strip()
        if is_final:
            self._words_due = False
            self._interim = ""
            if text:
                self._finals.append(text)
        else:
            self._interim = text
        if self._left is not None:
            self._save_last_words()

    def _match(self, text: str) -> tuple[Match, str]:
        """How a turn outside of the dialog starts one."""
        if not self._settings.feedback_enabled:
            return Match.NO, ""
        match, words = match_feedback(text)
        # Do not break into a call between people for a guess.
        with_people = self._state.mode is AgentMode.ASSISTED or not self._state.ai_enabled
        return (Match.NO, "") if match is Match.MAYBE and with_people else (match, words)

    def claims(self, text: str) -> bool:
        """True if ``on_turn`` can take this turn. For an LLM request that starts
        before ``on_turn``: a comment must not go to the LLM (#2684)."""
        text = text.strip()
        if self._left is None and self._needs_answer(text):
            return False
        if self.active or self._left is not None:
            return True
        return text != self._no_feedback and self._match(text)[0] is not Match.NO

    def on_turn(self, message: Any) -> bool:
        """True if the turn belongs to the dialog: the AI must not answer it.

        Never waits: livekit-agents holds the next turn until this returns.
        """
        text = (message.text_content or "").strip()
        self._turn_due = False
        in_turn = [i for i, final in enumerate(self._finals) if final in text]
        if in_turn:
            del self._finals[: in_turn[-1] + 1]
        if self._left is not None:
            return True  # on_transcript has these words
        if not text:
            return self.active
        if self._needs_answer(text):
            self._leave_with_words(text)
            return False
        if self._phase is Phase.IDLE:
            return self._on_idle_turn(text)
        self._stop_timer()
        self._step += 1
        plain = _plain(text)
        if self._phase is Phase.CONFIRM:
            return self._on_confirm_turn(message, text, plain)
        if self._state.mode is not AgentMode.ASSISTED and find_wish(text) == (Wish.YES, False):
            self._leave_for_person()
            return False
        if self._phase is Phase.MORE and self._on_more_answer(plain):
            return True
        if self._phase is Phase.LISTEN and _CANCEL_RE.match(plain):
            if self._new_words_from:  # the first words are saved already
                self._spawn(self._delete())
            else:
                self._reset()
                self._spawn(self._say(CANCELLED))
            return True
        self._add_words(text, plain)
        return True

    def _needs_answer(self, text: str) -> bool:
        """A danger, or a request for a person with other words around it. Those words can
        be an emergency that the patterns do not know."""
        if _is_danger(text):
            return True
        return self._state.mode is not AgentMode.ASSISTED and find_wish(text) == (Wish.YES, True)

    def _leave_with_words(self, text: str) -> None:
        """The AI must answer this now, and PersonRequest gets it too. It can also be a
        normal comment ("When there was a fire, you were slow"), so the comment is saved
        with these words."""
        self._no_feedback = ""
        self._last_question = text[:MAX_CONTEXT_CHARS]
        item = self._item
        if self._phase is Phase.IDLE:
            match, words = self._match(text)
            if match is not Match.YES or not words:
                return
            item, text = self._new_item(), words
        elif self._phase is Phase.CONFIRM:
            item = None  # the caller did not say yes
        if item is not None:
            item.parts.append(text)
            item.partial = True
            item.end_ms = self._state.now_offset_ms()
            self._save_quietly(item)
        self._reset()

    def _leave_for_person(self) -> None:
        """"I want to talk to a person", and no other word: this is no comment. Keep the
        comment of before, and let PersonRequest have the turn (#2742)."""
        # In MORE, all words are saved already.
        if self._item is not None and self._phase is not Phase.MORE and self._heard_words():
            self._save_quietly(self._item)
        self._reset()

    def on_caller_left(self) -> None:
        """The caller hung up or dropped, maybe in the middle of a comment."""
        if self._left is not None:
            return
        item = self._item
        self._left = _Left(self._phase, item, list(item.parts) if item else [])
        if self._phase is Phase.LISTEN and item is not None and item.parts:
            item.partial = True
            self._save_quietly(item)
        self._reset()
        self._save_last_words()
        if self._words_due:
            self._last_words = asyncio.create_task(self._wait_for_last_words())

    def on_caller_back(self) -> None:
        """A dropped caller connected again: the feedback of before is closed."""
        self._left = None
        self._finals.clear()
        self._interim = ""

    async def before_close(self) -> None:
        """Call this while speech-to-text still runs (Agent.on_exit): the end of
        the session cancels a transcript that is not ready."""
        self.on_caller_left()
        if self._last_words is not None:
            await self._last_words

    async def aclose(self) -> None:
        self.on_caller_left()
        if self._last_words is not None:
            self._last_words.cancel()
        self._stop_timer()
        if self._tasks:
            await asyncio.wait(self._tasks, timeout=CLOSE_SECONDS)
        for task in list(self._tasks):
            task.cancel()  # the store still has an unsaved comment
        await self._store.aclose()

    # Turns -----------------------------------------------------------------

    def _on_idle_turn(self, text: str) -> bool:
        self._no_feedback = ""
        match, words = self._match(text)
        if match is Match.NO:
            self._last_question = text[:MAX_CONTEXT_CHARS]
            return False
        logger.info("feedback dialog: session=%s match=%s", self._state.session_id, match.value)
        self._step += 1
        self._asked_again = False
        self._item = self._new_item()
        if words:
            self._item.parts.append(words)
        if match is Match.MAYBE:
            self._original = text
            self._phase = Phase.CONFIRM
            self._spawn(self._ask(CONFIRM))
        elif words:
            self._spawn(self._save(ask_more=True))
        else:
            self._listen()
        return True

    def _on_confirm_turn(self, message: Any, text: str, plain: str) -> bool:
        if _NO_RE.match(plain) or _CANCEL_RE.match(plain):
            self._answer_original()
            return True
        yes = _YES_RE.match(text)
        if yes is None:
            # Not an answer to the question: the AI gets both turns.
            message.content = [f"{self._original} {text}"]
            self._last_question = text[:MAX_CONTEXT_CHARS]
            self._reset()
            return False
        if rest := yes["rest"].strip():
            assert self._item is not None
            again, words = match_feedback(rest)
            # "Yes, I want to leave feedback" adds no comment.
            if again is not Match.YES or words:
                self._item.parts.append(words or rest)
        if self._item is not None and self._item.parts:
            self._spawn(self._save(ask_more=True))
        else:
            self._listen()
        return True

    def _on_more_answer(self, plain: str) -> bool:
        """The answers to "Anything else?" that are not a comment."""
        if _WITHDRAW_RE.match(plain):
            self._spawn(self._delete())
        elif _NO_RE.match(plain) or _CANCEL_RE.match(plain):
            self._reset()
            self._spawn(self._say(GO_ON))
        elif (yes := _YES_RE.match(plain)) and not yes["rest"]:
            self._listen(prompt=ASK_SHORT)
        else:
            return False
        return True

    def _add_words(self, text: str, plain: str) -> None:
        assert self._item is not None
        if self._phase is Phase.MORE:
            self._listen(prompt=None)
        done = bool(_DONE_RE.match(plain))
        if not done:
            words = _DONE_TAIL_RE.sub("", text)
            done = words != text
            self._item.parts.append(words)
        self._item.end_ms = self._state.now_offset_ms()
        if self._phase is Phase.SAVING:
            return  # _save sees the new words
        if done or asyncio.get_running_loop().time() >= self._deadline:
            self._finish()
        else:
            self._start_timer()

    # Steps -----------------------------------------------------------------

    def _new_item(self) -> FeedbackItem:
        return FeedbackItem(
            start_ms=self._state.now_offset_ms(),
            occurred_at=datetime.now(UTC),
            last_question=self._last_question,
            last_answer=self._last_answer,
            agent_mode=self._state.mode.value,
            ai_enabled=self._state.ai_enabled,
        )

    def _listen(self, prompt: str | None = ASK) -> None:
        self._phase = Phase.LISTEN
        self._step += 1
        loop = asyncio.get_running_loop()
        self._deadline = loop.time() + self._settings.feedback_max_seconds
        self._new_words_from = len(self._item.parts) if self._item else 0
        if prompt is not None:
            short = self._state.mode is AgentMode.ASSISTED
            self._spawn(self._ask(ASK_SHORT if short else prompt))

    def _heard_words(self) -> bool:
        """The caller said a comment in this LISTEN phase."""
        return self._item is not None and len(self._item.parts) > self._new_words_from

    def _finish(self) -> None:
        if self._heard_words():
            self._spawn(self._save(ask_more=False))
            return
        saved_before = self._new_words_from > 0
        self._reset()
        self._spawn(self._say(GO_ON if saved_before else NOTHING_SAVED))

    def _on_silence(self) -> None:
        self._timer = None
        self._step += 1
        if self._phase is Phase.CONFIRM:
            self._answer_original()
        elif self._phase is Phase.MORE:
            self._reset()
            self._spawn(self._say(GO_ON))
        elif self._phase is Phase.LISTEN:
            if not self._heard_words() and not self._asked_again:
                self._asked_again = True
                self._spawn(self._ask(ASK_AGAIN))
            else:
                self._finish()

    def _answer_original(self) -> None:
        """No feedback wanted: the AI answers what the caller said first."""
        text = self._no_feedback = self._original
        self._last_question = text[:MAX_CONTEXT_CHARS]
        self._reset()
        if self._state.ai_enabled and self._state.mode is AgentMode.SOLO:
            self._session.generate_reply(user_input=text)

    async def _save(self, *, ask_more: bool) -> None:
        item = self._item
        assert item is not None
        self._phase = Phase.SAVING
        if item.end_ms is None:
            item.end_ms = self._state.now_offset_ms()
        while True:
            count = len(item.parts)
            saved = await self._store.save(item)
            if self._item is not item:  # the caller left
                return
            if len(item.parts) == count:
                break
        self._step += 1
        if not saved:
            self._reset()
            await self._say(NOT_SAVED)
        elif ask_more:
            self._phase = Phase.MORE
            await self._ask(SAVED_MORE)
        else:
            self._reset()
            await self._say(SAVED)

    async def _delete(self) -> None:
        item = self._item
        self._reset()
        assert item is not None
        await self._say(DELETED if await self._store.delete(item) else NOT_DELETED)

    async def _wait_for_last_words(self) -> None:
        """The caller left during or just after speech. Give speech-to-text
        silence, so that it ends the utterance, and wait for the transcript."""
        try:
            # commit_user_turn adds the silence only while the input is off. It
            # reads this in the call, so the input is on again for a caller who
            # comes back.
            self._session.input.set_audio_enabled(False)
            try:
                done = self._session.commit_user_turn(
                    transcript_timeout=LAST_WORDS_SECONDS, skip_reply=True
                )
            finally:
                self._session.input.set_audio_enabled(True)
            await done
        except RuntimeError:
            logger.warning("last words not transcribed: the session is closed")

    def _save_last_words(self) -> None:
        """Handle the words that came after the last turn of a caller who left."""
        left = self._left
        text = " ".join([*self._finals, self._interim]).strip()
        if left is None or not text:
            return
        item, plain = left.item, _plain(text)
        if left.phase is Phase.IDLE:
            # "Feedback, too slow." and a hang-up before the turn ended.
            match, words = match_feedback(text)
            if not self._settings.feedback_enabled or match is not Match.YES or not words:
                return
            item = left.item = item or self._new_item()
            item.parts = [words]
        elif item is None:
            return
        elif left.phase is Phase.CONFIRM:
            yes = _YES_RE.match(text)
            if yes is None or not left.parts:
                return  # the caller did not agree
        elif left.phase is Phase.MORE and _WITHDRAW_RE.match(plain):
            self._spawn(self._delete_and_ignore(item))
            return
        elif left.phase is Phase.MORE and (_NO_RE.match(plain) or _CANCEL_RE.match(plain)):
            return
        elif left.phase is Phase.LISTEN and _CANCEL_RE.match(plain):
            self._spawn(self._delete_and_ignore(item))
            return
        elif _DONE_RE.match(plain):
            return
        else:
            item.parts = [*left.parts, _DONE_TAIL_RE.sub("", text)]
        item.partial = left.phase is not Phase.CONFIRM
        item.end_ms = self._state.now_offset_ms()
        self._save_quietly(item)

    def _save_quietly(self, item: FeedbackItem) -> None:
        self._store.add(item)  # now: the job can end before the task runs
        self._spawn(self._save_and_ignore(item))

    async def _save_and_ignore(self, item: FeedbackItem) -> None:
        await self._store.save(item)

    async def _delete_and_ignore(self, item: FeedbackItem) -> None:
        await self._store.delete(item)

    def _reset(self) -> None:
        self._stop_timer()
        self._phase = Phase.IDLE
        self._item = None
        self._original = ""
        self._step += 1

    # Timer -----------------------------------------------------------------

    def _stop_timer(self) -> None:
        if self._timer is not None:
            self._timer.cancel()
            self._timer = None

    def _start_timer(self) -> None:
        """Wait for the caller. The end of a comment is a short silence."""
        self._stop_timer()
        if self._speaking or self._phase in (Phase.IDLE, Phase.SAVING):
            return
        s = self._settings
        wait = s.feedback_no_speech_seconds
        if self._phase is Phase.MORE:
            wait = s.feedback_more_seconds
        elif self._phase is Phase.LISTEN and self._heard_words():
            wait = s.feedback_silence_seconds
        if self._turn_due:
            # Speech-to-text and the end-of-turn check can take some seconds.
            wait = max(wait, s.feedback_silence_seconds * 2)
        self._timer = asyncio.get_running_loop().call_later(wait, self._on_silence)

    # Speech ----------------------------------------------------------------

    async def _ask(self, text: str) -> None:
        """Say a prompt, then wait for the answer."""
        step = self._step
        await self._say(text)
        if step == self._step:
            self._start_timer()

    async def _say(self, text: str) -> None:
        """Say a fixed text, also when the AI is off."""
        self._sink.emit(role="agent", identity="agent", source="agent_llm", text=text)
        # A second try: "AI off" during the prompt cuts it.
        for _ in range(2):
            ai_was_on = self._state.ai_enabled
            try:
                self._session.output.set_audio_enabled(True)
                handle = self._session.say(text, add_to_chat_ctx=False)
                await handle.wait_for_playout()
            except RuntimeError:
                logger.warning("feedback prompt not spoken: the session is closed")
                return
            finally:
                self._session.output.set_audio_enabled(self._state.ai_enabled)
            if not (handle.interrupted and ai_was_on and not self._state.ai_enabled):
                return

    def _spawn(self, coro: Coroutine[Any, Any, None]) -> None:
        task = asyncio.create_task(coro)
        self._tasks.add(task)
        task.add_done_callback(self._task_done)

    def _task_done(self, task: asyncio.Task) -> None:
        self._tasks.discard(task)
        if not task.cancelled() and (exc := task.exception()) is not None:
            logger.error("feedback dialog failed", exc_info=exc)
            self._reset()  # give the call back to the AI
