"""The caller hears who joins, and can end the call by voice (#2624).

A supporter can join with a join code and a name, without sign-in. The caller
often cannot see the screen, so the agent says the name and "not verified" as
soon as the person is in the room. This is fixed text, not LLM output:

* The name is untrusted. It is not in the prompt, the chat context or the
  transcript, and ``spoken_name`` removes what could change the sentence.
* "Not verified" comes before and after the name, and the caller cannot
  interrupt it by accident.
* **It fails closed.** A supporter without sign-in can send no sound, picture or
  data before the notice is over: the backend gives a room token without that right,
  and the agent gives the right after the notice. Without a working speech service,
  the agent plays a recorded clip. If that also fails, the supporter goes out.
* The right to speak ends with the connection. LiveKit gives the client a token that
  still has it, so the agent takes it away at each new connection.
* A supporter with a bad connection must not hurt the caller: there is one notice
  for each person, it stops when the person leaves, and it never closes the call.
  Its audio is made once. A supporter who joins too often goes out.

"Hang up" and "End the call" work at any time, in every mode and with the AI off.
"""

from __future__ import annotations

import asyncio
import enum
import logging
import re
import time
import unicodedata
from collections.abc import AsyncIterator, Awaitable, Callable
from pathlib import Path

from livekit import rtc
from livekit.agents import tts, utils
from livekit.agents.types import APIConnectOptions

from . import UNVERIFIED_SUPPORT_PREFIX
from .state import SessionState

logger = logging.getLogger("support-agent.join")

# The caller's app or screen reader speaks first; do not talk at the same time.
NOTICE_DELAY_SECONDS = 2.0
SPEECH_TIMEOUT_SECONDS = 8.0
CONFIRM_SECONDS = 12.0
# The same question at most so many times, one after the other: the caller possibly
# talks to the supporter. "Hang up" works at any time.
MAX_QUESTIONS = 3
MAX_SPOKEN_NAME = 40
# A new connection of one supporter in 60 s. More is no bad connection: it only
# keeps the agent busy, so that it cannot listen to the caller.
MAX_JOINS_PER_MINUTE = 5
# With a supporter without sign-in in the call, the agent tells the backend that it
# is there. BEAT_LOST_SECONDS is in the backend (services/agent_watch.py).
BEAT_SECONDS = 1.0

NOT_VERIFIED_LOG = "Not verified. A person without sign-in joined the call as your supporter."
VERIFIED_LOG = "A supporter with sign-in joined the call."
_NOTICE_END = (
    "This name is not verified. If you do not know them, say hang up, and I will end the call."
)
# The words of the recorded clip (made with Kokoro, voice af_heart).
CLIP = Path(__file__).with_name("assets") / "not_verified.ogg"
CLIP_TEXT = f"{NOT_VERIFIED_LOG} The name they typed is on the screen. {_NOTICE_END}"
CONFIRM_TEXT = "Do you want to end the call? Say yes."

# --- "end the call" -----------------------------------------------------


class EndRequest(enum.IntEnum):
    NO = 0
    ASK = 1  # possibly: ask the caller
    YES = 2


_PERSON = (
    r"(?:him|her|them|it|this(?: (?:man|woman|person|guy|caller|one))?"
    r"|that(?: (?:man|woman|person|guy|caller|one))?)"
)
_CALL = r"(?:the|this|my) (?:phone )?(?:call|line)"
_STRONG = (
    rf"(?:(?:end|stop|finish|close) {_CALL}|disconnect (?:me|the call)"
    rf"|(?:hang up|hangup)(?: (?:the call|the phone|on {_PERSON}))?)"
)
# Only people: "take it out" and "get rid of it" are about things.
_HUMAN = r"(?:him|her|them|(?:this|that) (?:man|woman|person|guy|caller))"
_UNCLEAR = (
    rf"(?:(?:cut|drop|leave|terminate|quit)(?: off)? {_CALL}|disconnect {_PERSON}"
    rf"|get {_HUMAN} (?:off|out of) {_CALL}|kick {_HUMAN} (?:off|out)|get rid of {_HUMAN})"
)
_ONLY_STRONG = re.compile(rf"{_STRONG}(?: {_STRONG})*")
_ONLY_UNCLEAR = re.compile(rf"{_UNCLEAR}(?: {_UNCLEAR})*")
# Without punctuation: "I don't know them hang up". The phrase must be at the end:
# "I hang up my coat" is an ordinary sentence.
_AT_THE_END = re.compile(
    r"(.+?) (?:(?:please|can you|could you|will you|would you|just|so|then|now) )*"
    rf"(?:({_STRONG})|{_UNCLEAR})(?: {_STRONG}| {_UNCLEAR})*"
)
# "Hang up I don't know them."
_AT_THE_START = re.compile(
    rf"(?:{_STRONG}|{_UNCLEAR}) ((?:please |because )?(?:i|we|who|never|this|he|she)\b.*)"
)
# "End call" is the name of the button, which a screen reader says aloud.
# Speech-to-text often writes "in the call" or "and the call" for "end the call".
# So the notice tells the caller to say "hang up".
_WEAK = frozenset({"end call", "and the call", "in the call", "end the", "disconnect"})
_LEAD = re.compile(
    r"^(?:um+|uh+|er+|ah|oh|well|so|and|then|yes|yeah|yep|no|hey|hi|ok|okay|stop|wait|please|just"
    r"|now|assistant|agent|ai|let's|let us|go ahead and|i said"
    r"|(?:can|could|would|will) (?:you|we|i)"
    r"|i (?:want|need|wish) (?:you )?to|i(?:'d| would) like (?:you )?to)\s+"
)
_TAIL = re.compile(
    r"\s+(?:please|now|right now|immediately|assistant|agent|for me|thanks|thank you|yes)$"
)
_POLITE = re.compile(r"\b(?:can|could|would|will) you\b|\bplease\b")
_NEGATION = r"(?:don't|dont|do not|not|never|won't|can't|cannot|shouldn't|didn't|did not)"
_ENDS_NEGATED = re.compile(rf"\b{_NEGATION}$")
_ONLY_NEGATED = re.compile(_NEGATION)
# The word before the phrase gives it another meaning: "he had to hang up".
_OTHER_MEANING = re.compile(
    rf"\b(?:{_NEGATION}|to|if|when|will|would|did|does|do|should|must|may|might|always|say|said|can|could"
    r"|says|i|you|they|we|he|she|people|who|the|a|my)$"
)
# "The name is hang up", but also "I don't know who that is hang up".
_MAYBE_OTHER_MEANING = re.compile(r"\b(?:is|are|that|which)$")
# The caller does not know the person: then "hang up" at the end is clear.
_STRANGER = re.compile(
    rf"\b{_NEGATION} (?:really |even )?(?:know|trust|want|recogni[sz]e)\b|\bwho (?:is|are)\b"
    r"|\bnever heard\b|\bstranger\b|\bwrong person\b|\bnot (?:my|the)\b"
)

# --- the answer to "Do you want to end the call? Say yes." ---------------

_FILLER = re.compile(
    r"^(?:(?:um+|uh+|er+|ah|oh|well|so|and|then|please|hey|assistant|agent|i said|i say)(?: |$))+"
)
_YES = re.compile(r"(?:yes|yeah|yep|yup|yea|yah)\b ?")
# Without "yes", only a complete answer.
_YES_WORDS = frozenset(
    {"sure", "ok", "okay", "i do", "do", "do it", "do that", "end it", "correct", "right",
     "of course", "absolutely", "definitely", "go ahead", "exactly"}
)
_NEGATED_END = re.compile(
    rf"\b{_NEGATION} (?:(?:please|ever|you|just|want to|want you to) )*"
    rf"(?:{_STRONG}|{_UNCLEAR}|(?:end|do|stop) (?:it|that|this)\b)"
)
# "Yes ... no, wait": the caller takes the "yes" back.
_TAKES_BACK = re.compile(
    r"(?:(?:i mean|actually|sorry|or|but|yes|yeah|wait|not) )*(?:no|nope|wait|not yet|not now)"
    r"(?: (?:no|nope|wait|sorry|thanks|thank you|please|not yet|not now))*"
)
# "Yes, keep the call going", "Yes, I know him": a "yes" to something else. With a
# negation before it ("I don't know him"), it is a "yes" to the question.
_OTHER_YES = re.compile(
    rf"(?P<negated>\b(?:{_NEGATION}|no|\w+n't)(?: \w+){{0,3}}? )?"
    r"\b(?:keep\w*(?: talking| going)?|stay\w*|continue\w*|wait\w*|later|first|(?:go|goes|going|carry|leave it) on"
    r"|moment|minutes?|seconds?|when|until|unless|after|what|hear|see|talk(?:ing)?|(?:is|are) on"
    rf"|(?:know|trust|like|recogni[sz]e) (?:{_HUMAN}|who)|let {_HUMAN}(?: \w+)?|friend"
    r"|my (?:\w+ )?(?:son|daughter|husband|wife|partner|mother|father|mom|dad|brother|sister"
    r"|neighbou?r|helper|nurse|doctor|colleague|family))\b"
)
_NO = re.compile(r"(?:no|nope|nah)\b(?! idea)|.*\b(?:no|nope)(?: thanks| thank you)?$")


def _own_words_removed(words: str) -> str:
    """Without the agent's question, which the phone can hear from its own speaker."""
    question = _words(CONFIRM_TEXT).split()
    for start in range(len(question) - 1):  # each end of the question: "... say yes"
        end = " ".join(question[start:])
        if words == end or words.startswith(f"{end} "):
            return words[len(end) :].strip()
    return words


def answer_to_question(text: str, clear: EndRequest) -> EndRequest | None:
    """YES: end the call. NO: the call goes on. ASK: not clear, so ask again.
    None: no answer. ``clear`` is the ``end_request`` of the text."""
    words = _FILLER.sub("", _own_words_removed(_words(text)))
    if not words:
        return None
    if (yes := _YES.match(words)) is not None:
        rest = words[yes.end() :]
        if _NEGATED_END.search(rest) or _TAKES_BACK.fullmatch(rest):
            return EndRequest.ASK
        other = any(not m["negated"] for m in _OTHER_YES.finditer(rest))
        return EndRequest.ASK if other and clear is not EndRequest.YES else EndRequest.YES
    if clear is EndRequest.YES or _core(words) in _YES_WORDS or words in _YES_WORDS:
        return EndRequest.YES
    if _NEGATED_END.search(words) or _NO.match(words) or _ONLY_NEGATED.fullmatch(_core(words)):
        return EndRequest.NO
    if clear is EndRequest.ASK and not _not_clear(words):
        return EndRequest.YES  # the second request
    if len(words.split()) > 1 and f" {words} " in f" {_words(CONFIRM_TEXT)} ":
        return None
    return EndRequest.ASK


def _words(text: str) -> str:
    return " ".join(re.findall(r"[a-z']+", text.lower().replace("\u2019", "'")))


def _core(words: str) -> str:
    """Without the polite words around it. Look for the phrase before each step:
    "stop the call" starts with a lead word."""
    while not (_ONLY_STRONG.fullmatch(words) or _ONLY_UNCLEAR.fullmatch(words)):
        shorter = _TAIL.sub("", words)
        if shorter == words:
            shorter = _LEAD.sub("", words)
        if shorter == words:
            break
        words = shorter
    return words


def _clause_request(words: str) -> EndRequest:
    """One part of a sentence, without punctuation."""
    core = _core(words)
    if _ONLY_STRONG.fullmatch(core):
        return EndRequest.YES
    if words in _WEAK or core in _WEAK or _ONLY_UNCLEAR.fullmatch(core):
        return EndRequest.ASK
    match = _AT_THE_START.fullmatch(core)
    if match is not None and _STRANGER.search(match[1]):
        return EndRequest.ASK
    match = _AT_THE_END.fullmatch(core)
    if match is None or _OTHER_MEANING.search(match[1]):
        return EndRequest.NO
    stranger = _STRANGER.search(match[1])
    if _MAYBE_OTHER_MEANING.search(match[1]):
        return EndRequest.ASK if stranger else EndRequest.NO
    return EndRequest.YES if stranger and match[2] is not None else EndRequest.ASK


def end_request(text: str) -> EndRequest:
    """Does the caller ask to end the call? A clear request is a sentence of its
    own, with polite words around it, or comes after "I don't know them". "Do not
    hang up" is not a request. If the words can have another meaning, the agent
    asks."""
    found = EndRequest.NO
    text = text.lower().replace("\u2019", "'")
    if re.search(r"\bbutton\b|\bdouble.?tap\b", text):
        return EndRequest.NO  # the screen reader of the caller
    for sentence, mark in re.findall(r"([^.!?;]+)([.!?;]*)", text):
        only_lead_words = True
        stranger = False
        before = ""
        for clause in sentence.split(","):
            words = _words(clause)
            if not words:
                continue
            result = _clause_request(words)
            if result is EndRequest.YES:
                question = "?" in mark and not _POLITE.search(words)
                if question or not (only_lead_words or stranger):
                    result = EndRequest.ASK
            if _ENDS_NEGATED.search(before):
                # "Don't, hang up": no. "No, I don't, hang up": ask.
                only_no = _ONLY_NEGATED.fullmatch(_core(before))
                result = EndRequest.NO if only_no else min(result, EndRequest.ASK)
            found = max(found, result)
            only_lead_words = only_lead_words and _core(f"{words} x") == "x"
            stranger = stranger or bool(_STRANGER.search(words))
            before = words
    return min(found, EndRequest.ASK) if _not_clear(_words(text)) else found


# "I don't know them" is the only negation in a clear request.
_ANY_NEGATION = re.compile(rf"\b(?:{_NEGATION}|\w+n't)\b")
_DOUBT = re.compile(r"\b(?:if|when|unless|until|before|after)\b")


def _not_clear(words: str) -> bool:
    rest = _STRANGER.sub("", words)
    # "No, hang up" is clear, "Hang up? No." is not.
    last = max((m.end() for m in re.finditer(rf"\b(?:{_STRONG})\b", rest)), default=0)
    return bool(
        _ANY_NEGATION.search(rest)
        or _DOUBT.search(rest)
        or re.search(r"\b(?:no|wait|not)\b", rest[last:])
    )


# Any words about the end of a call. While a supporter without sign-in is there,
# the agent asks about each sentence with such words that is not a clear request: a
# question too much is fine, silence is not. So the rules above need no more cases.
_END_WORDS = re.compile(
    r"\b(?:hang(?:s|ing)? (?:\w+ ){0,2}up|hung up|hangup|hang app|disconnect\w*"
    r"|(?:end|stop|leav|finish|clos|cut|drop|terminat|quit)\w*(?: \w+){0,3} call(?:ing)?\b"
    r"|(?:and|in the) call$|^end (?:it|this|that)$"
    r"|(?:end|stop) (?:it|this|that) (?:now|please)|(?:want|like) to (?:end|stop) (?:it|this|that)"
    r"|(?:get|getting|got) rid of|go away|get out|(?:kick|remove|throw|send|make|get) (?:him|her|them|that|this)\b"
    r"|(?:don't|do not) (?:know|trust|want) (?:him|her|them)\b)"
)


def has_end_words(text: str) -> bool:
    words = _words(text)
    # Not the agent's own words from the speaker of the phone, but what comes after.
    if len(words.split()) >= 6 and any(words in _words(t) for t in (CLIP_TEXT, CONFIRM_TEXT)):
        return False
    for own in (
        "if you do not know them say hang up and i will end the call",
        "say hang up and i will end the call",
        _words(CONFIRM_TEXT),
    ):
        words = words.replace(own, " ")
    return bool(_END_WORDS.search(words))


# --- the notice ---------------------------------------------------------


def spoken_name(raw: str) -> str:
    """Only words: without punctuation, a name cannot make a new sentence. It
    also cannot say that it is verified. (The backend refuses such names; this
    is the second check.)"""
    chars = [
        ch if unicodedata.category(ch)[0] in "LMN" or ch in "'\u2019-" else " "
        for ch in unicodedata.normalize("NFKC", raw)
    ]
    name = " ".join("".join(chars).split())
    words = [re.sub(r"[\W_]", "", w) for w in name.lower().split()]
    if any(re.search("verif|veryf", w) for w in words):
        return ""
    # Also "veri fied": the voice reads it as one word. (Not a search in the joined
    # text: "Oliver Ifill" is a name.)
    joined = {"".join(words[i:j]) for i in range(len(words)) for j in range(i, len(words) + 1)}
    if joined & {"verified", "veryfied", "verifies", "signedin"}:
        return ""
    return name[:MAX_SPOKEN_NAME].strip()


def notice_text(name: str, *, verified: bool) -> str:
    said = spoken_name(name)
    if verified:
        return f"{said or 'A supporter'} joined the call. This supporter is signed in."
    named = f"The name they typed is {said}." if said else "They typed a name that I cannot read."
    return f"{NOT_VERIFIED_LOG} {named} {_NOTICE_END}"


async def synthesize(engine: tts.TTS, text: str) -> list[rtc.AudioFrame]:
    """All the audio of ``text``, or an error. Unlike the agent's normal voice, it
    never falls back to tones."""
    options = APIConnectOptions(max_retry=0, timeout=SPEECH_TIMEOUT_SECONDS)
    if engine.capabilities.streaming:
        stream = engine.stream(conn_options=options)
        stream.push_text(text)
        stream.end_input()
    else:
        stream = engine.synthesize(text, conn_options=options)
    async with stream:
        frames = [ev.frame async for ev in stream]
    if sum(f.duration for f in frames) < 0.03 * len(text):
        raise RuntimeError("the speech service gave too little audio")
    return frames


async def clip_frames() -> list[rtc.AudioFrame]:
    return [f async for f in utils.audio.audio_frames_from_file(str(CLIP), sample_rate=24000)]


async def _iterate(frames: list[rtc.AudioFrame]) -> AsyncIterator[rtc.AudioFrame]:
    for frame in frames:
        yield frame


class JoinNotice:
    def __init__(
        self,
        *,
        session,
        state: SessionState,
        sink,
        room: rtc.Room,
        speech: tts.TTS | None,
        permit_speech: Callable[[str, bool], Awaitable[object]],
        remove_supporter: Callable[[str], Awaitable[object]],
        delete_room: Callable[[], Awaitable[object]],
        on_error: Callable[[BaseException], None],
        wants_person: Callable[[str], bool] = lambda text: False,
        delay: float = NOTICE_DELAY_SECONDS,
    ) -> None:
        self._session = session
        self._state = state
        self._sink = sink
        self._room = room
        self._speech = speech
        self._permit_speech = permit_speech
        self._wants_person = wants_person
        self._remove_supporter = remove_supporter
        self._delete_room = delete_room
        self._on_error = on_error
        self._delay = delay
        self._ending = False
        self._confirm_until = 0.0
        self._questions = 0  # one after the other, without a clear answer
        self._asking: object | None = None  # the question that is open
        self._claimed_until = 0.0
        self._last_words = ("", 0.0)
        self._speaking = 0  # texts that play or wait
        self._permitted: dict[str, str] = {}  # sid by identity, after the notice
        self._restore = False  # the backend possibly took a right away
        self._beat_task: asyncio.Task | None = None
        self._tasks: set[asyncio.Task] = set()
        self._notices: dict[str, tuple[str, asyncio.Task]] = {}  # sid, task; by identity
        self._joins: dict[str, list[float]] = {}  # by identity
        self._permissions: dict[str, asyncio.Lock] = {}  # by identity
        self._audio: dict[str, asyncio.Task[tuple[str, list[rtc.AudioFrame]]]] = {}  # by name

    def attach(self) -> None:
        @self._room.on("participant_connected")
        def _on_connect(p: rtc.RemoteParticipant) -> None:
            if p.identity.startswith("support-"):
                now = time.monotonic()
                joins = [t for t in self._joins.get(p.identity, []) if now - t < 60]
                too_often = len(joins) >= MAX_JOINS_PER_MINUTE
                # A refused join does not count, so the person can soon come back.
                self._joins[p.identity] = joins if too_often else [*joins, now]
                self._start_notice(p, too_often=too_often)
            elif p.identity == self._state.caller_identity:
                # The caller was away and could have missed it.
                self._announce_present()

        @self._room.on("participant_disconnected")
        def _on_disconnect(p: rtc.RemoteParticipant) -> None:
            if self._permitted.get(p.identity) == p.sid:
                del self._permitted[p.identity]
            sid, notice = self._notices.get(p.identity, ("", None))
            if notice is not None and sid == p.sid:  # not the notice of a newer connection
                del self._notices[p.identity]
                notice.cancel()

        @self._session.on("user_input_transcribed")
        def _on_speech(ev) -> None:
            if ev.is_final and not self._ending:
                self._on_words(ev.transcript or "")

        self._announce_present()

    def claims(self, text: str) -> bool:
        """These words can be for this class: do not send them to the LLM. Without
        a side effect, because the LLM request can start before the end of the turn."""
        if self._other_request(text, end_request(text)):
            return False
        return time.monotonic() < self._confirm_until or self._request(text) is not EndRequest.NO

    def _other_request(self, text: str, clear: EndRequest) -> bool:
        """The caller asks for a person (person_request.py), and does not clearly end
        the call. The same words can hold an emergency, which the LLM must answer."""
        return clear is not EndRequest.YES and self._wants_person(text)

    def _request(self, text: str) -> EndRequest:
        request = end_request(text)
        if request is EndRequest.NO and self._unverified_here() and has_end_words(text):
            return EndRequest.ASK
        return request

    def _unverified_here(self) -> bool:
        return any(
            i.startswith(UNVERIFIED_SUPPORT_PREFIX) for i in self._room.remote_participants
        )

    def claims_turn(self) -> bool:
        """The last words of the caller were for this class: no reply to them."""
        claimed = time.monotonic() < self._claimed_until
        self._claimed_until = 0.0
        return claimed

    def _on_words(self, text: str) -> None:
        now = time.monotonic()
        before, at = self._last_words
        words = _words(text)
        if not words:
            return
        self._last_words = (words, now)
        clear = end_request(text)
        if self._other_request(text, clear):
            if now < self._confirm_until:
                # The call goes on. The question must stop: while it plays, the SDK
                # does not handle the turn of the caller at all.
                self._session.interrupt(force=True)
            self._confirm_until = self._claimed_until = 0.0
            self._asking = None
            self._questions = 0
            return
        request = self._request(text)
        if now - at < 4 and _ENDS_NEGATED.search(before):
            # "Do not ... hang up", with a pause
            clear = EndRequest.NO
            request = min(request, EndRequest.ASK) if self._unverified_here() else clear
        confirming = now < self._confirm_until
        if confirming:
            answer = answer_to_question(text, clear)
            if answer is None:
                self._claimed_until = now + 5
                return  # the question stays open
            request = answer
            if request is EndRequest.ASK and self._questions >= MAX_QUESTIONS:
                request = EndRequest.NO
        else:
            self._questions = 0
        self._confirm_until = 0.0
        self._asking = None
        if request is EndRequest.NO and not confirming:
            return
        self._claimed_until = now + 5
        logger.info("the caller possibly asked to end the call: %s", request.name)
        if request is EndRequest.YES:
            self._ending = True
            self._spawn(self._end_call())
        elif request is EndRequest.ASK:
            self._questions += 1
            self._spawn(self._ask())
        else:
            self._spawn(self._say("The call goes on."))

    def _announce_present(self) -> None:
        for p in self._room.remote_participants.values():
            if p.identity.startswith("support-"):
                self._start_notice(p)

    def _start_notice(self, p: rtc.RemoteParticipant, *, too_often: bool = False) -> None:
        """One notice for each person: a new join replaces the old one."""
        self._permitted.pop(p.identity, None)
        if (old := self._notices.get(p.identity)) is not None:
            old[1].cancel()
        self._notices[p.identity] = (p.sid, self._spawn(self._announce(p, too_often)))

    def _caller_here(self) -> rtc.RemoteParticipant | None:
        return self._room.remote_participants.get(self._state.caller_identity)

    def _still_here(self, p: rtc.RemoteParticipant) -> bool:
        now = self._room.remote_participants.get(p.identity)
        return now is not None and now.sid == p.sid

    def _spawn(self, coro) -> asyncio.Task:
        task = asyncio.create_task(self._guard(coro))
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)
        return task

    async def _guard(self, coro) -> None:
        try:
            await coro
        except Exception as exc:
            logger.exception("join notice failed")
            self._on_error(exc)

    async def _permit(self, identity: str, allowed: bool) -> None:
        """One change at a time, also if the notice is cancelled: a late "yes" for
        the old connection must not come after the "no" for the new one."""
        lock = self._permissions.setdefault(identity, asyncio.Lock())

        async def change() -> None:
            async with lock:
                await self._permit_speech(identity, allowed)

        await asyncio.shield(asyncio.create_task(change()))

    async def _announce(self, p: rtc.RemoteParticipant, too_often: bool) -> None:
        # Both values are in the token that the backend signed.
        verified = p.attributes.get("verified") == "true" and not p.identity.startswith(
            UNVERIFIED_SUPPORT_PREFIX
        )
        if verified:
            # A bad connection: wait until it is quiet, but always say who is there.
            await asyncio.sleep(self._delay * (5 if too_often else 1))
            await self._say(notice_text(p.name or "", verified=True))
            self._log_notice(VERIFIED_LOG)
            return
        caller = self._caller_here()
        try:
            if too_often:
                raise RuntimeError("the supporter joins too often")
            await self._permit(p.identity, False)
            if caller is None:
                return  # nobody hears it; the notice starts when the caller is back
            _, audio = await asyncio.gather(
                asyncio.sleep(self._delay), self._notice_audio(p.name or "")
            )
            if self._ending:
                return
            if not await self._play(*audio):
                raise RuntimeError("the notice did not play to its end")
            if self._caller_here() is not caller:
                return  # the caller left during the notice; it starts again
            self._log_notice(NOT_VERIFIED_LOG)
            await self._permit(p.identity, True)
            if self._still_here(p):
                self._permitted[p.identity] = p.sid
        except Exception as exc:
            if self._ending or not self._still_here(p):
                return
            logger.exception("no notice, or no permission: remove the supporter")
            self._on_error(exc)
            # Not the call: the supporter is silent, so the caller is safe.
            await self._remove_supporter(p.identity)

    def start_heartbeat(self) -> None:
        async def loop() -> None:
            while True:
                try:
                    await self.beat()
                except Exception:
                    logger.exception("agent heartbeat failed")
                await asyncio.sleep(BEAT_SECONDS)

        self._beat_task = asyncio.create_task(loop())

    async def stop_heartbeat(self) -> None:
        if self._beat_task is not None:
            self._beat_task.cancel()

    async def beat(self) -> None:
        """Tell the backend that this agent works. Without these calls, the backend
        silences a supporter without sign-in. If only the connection to the backend
        was away, the caller heard the notice and this agent the whole time: then the
        same connection of the supporter gets the right back, without a new notice."""
        if not self._unverified_here():
            self._restore = False
            return
        try:
            answer = await self._state.beat(self._room.local_participant.identity)
        except Exception as exc:  # noqa: BLE001 -- the next one tries again
            if not self._restore:
                logger.warning("agent heartbeat not sent: %s", type(exc).__name__)
            self._restore = True
            return
        if not answer.get("active"):
            return  # another agent is in the call now
        if not (answer.get("silenced") or self._restore):
            return
        self._restore = True  # until all of it worked
        for identity, sid in list(self._permitted.items()):
            person = self._room.remote_participants.get(identity)
            if self._ending or self._caller_here() is None:
                return
            if (
                person is not None
                and person.sid == sid
                and self._permitted.get(identity) == sid
            ):
                await self._permit(identity, True)
        self._restore = False

    def _log_notice(self, text: str) -> None:
        self._sink.emit(role="agent", identity="agent", source="agent_llm", text=text)
        logger.info("announced the supporter: %s", text)

    async def _notice_audio(self, name: str) -> tuple[str, list[rtc.AudioFrame]]:
        """Made once for each name, also if the first notice is cancelled."""
        if name not in self._audio:
            self._audio[name] = asyncio.create_task(self._make_audio(name))
        return await asyncio.shield(self._audio[name])

    async def _make_audio(self, name: str) -> tuple[str, list[rtc.AudioFrame]]:
        if self._speech is not None:
            text = notice_text(name, verified=False)
            try:
                return text, await asyncio.wait_for(
                    synthesize(self._speech, text), SPEECH_TIMEOUT_SECONDS
                )
            except Exception as exc:
                logger.exception("no speech for the notice: play the recorded clip")
                self._on_error(exc)
        return CLIP_TEXT, await clip_frames()

    async def _play(self, text: str, frames: list[rtc.AudioFrame]) -> bool:
        """True if the caller heard all of it."""
        try:
            self._session.interrupt()
        except RuntimeError:
            pass  # another notice is on; this one follows it
        seconds = sum(f.duration for f in frames)
        return await self._speak(text, timeout=2 * seconds + 15, audio=_iterate(frames))

    async def _say(self, text: str) -> None:
        await self._speak(text, timeout=30)

    async def say_fixed(self, text: str) -> None:
        """Fixed text of person_request.py. The caller can interrupt it."""
        await self._speak(text, timeout=30, interruptible=True)

    async def _speak(
        self, text: str, *, timeout: float, interruptible: bool = False, **options
    ) -> bool:
        """Speak also with the AI off, then restore the switch.

        The caller cannot interrupt the texts of this class: the end of the caller's own
        turn ("Disconnect.") would stop the answer to it.
        """
        self._session.output.set_audio_enabled(True)
        self._speaking += 1
        handle = None
        try:
            handle = self._session.say(
                text, allow_interruptions=interruptible, add_to_chat_ctx=False, **options
            )
            await asyncio.wait_for(handle.wait_for_playout(), timeout)
            return not handle.interrupted
        finally:
            if handle is not None and not handle.done():
                handle.interrupt(force=True)  # too slow, or the person left
            self._speaking -= 1
            if not self._state.ai_enabled and not self._speaking:
                self._session.output.set_audio_enabled(False)

    async def _ask(self) -> None:
        self._asking = question = object()
        self._confirm_until = time.monotonic() + CONFIRM_SECONDS
        await self._say(CONFIRM_TEXT)
        if self._asking is question:  # not if the caller answered during the question
            self._confirm_until = time.monotonic() + CONFIRM_SECONDS

    async def _end_call(self) -> None:
        logger.info("the caller asked to end the call")
        try:
            self._session.interrupt(force=True)
            await asyncio.wait_for(self._say("Ending the call."), timeout=5)
        except Exception:
            logger.exception("could not say that the call ends")
        try:
            await self._state.end_call()
        except Exception as exc:
            logger.exception("the backend did not end the call: close the room")
            self._on_error(exc)
            try:
                await self._delete_room()
            except Exception:
                logger.exception("could not close the room")
                self._ending = False  # the caller can ask again
