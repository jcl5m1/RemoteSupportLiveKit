"""The LLM of the support agent: self-hosted Gemma, and nothing else (#2634).

Decision of the project owner (2026-12-30): the AI is Gemma on our own machine
(gx10). When it does not answer, the caller hears a spoken message and the call
goes on. There is no fallback to an outside LLM.

``GuardedLLM`` wraps the Gemma client:

- No first token in ``llm_first_token_seconds``, or a connection error: the
  reply is a fixed sentence. It goes through the normal reply path, so it is
  spoken and it is in the transcript. ``AgentSession`` sees no error (three LLM
  errors in a row would close the session).
- An emergency and a risky question have fixed texts (agent/plan.py, #2906).
- While Gemma is down, each turn gets the sentence at once, without a new wait.
  A background check asks for one token until Gemma answers again.
- ``on_down`` and ``on_up`` let the worker log the failure and tell the caller
  that the assistant is back.

The agent worker stays on the production VM. Thus the sentence also works when
all of gx10 is off.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import re
from collections.abc import Awaitable, Callable

import httpx
import openai as openai_sdk
from livekit.agents import DEFAULT_API_CONNECT_OPTIONS, APIConnectOptions, llm

from . import appointment, hints, outage, plan
from .claims import Claims
from .fit import SMALL_TOKENS, fit
from .hints import with_rule
from .person_request import (
    HOW_TO_ASK,
    Alert,
    PersonRequest,
    Wish,
    alert_went_out,
    earlier_alert,
    find_wish,
    is_own_text,
)
from .plan import DECLINED_TEXT

logger = logging.getLogger("support-agent.gemma")

BACK = "The AI assistant is back. How can I help you?"
BACK_ASSISTED = "The AI assistant is back."  # a support person leads the call

# A slow answer that comes in small pieces has no other limit.
_TOTAL_S = 30.0

# The SDK can ask for a reply before the turn is final and then ask again
# (preemptive generation). Both requests must get the full sentence.
_REPEAT_AFTER_S = 5.0


# After one of these warnings, the reply must not send the caller (or their hand
# with the phone) to the danger. The prompt says so too, but Gemma does not
# always obey: "Do not touch it. ... Please hold the phone closer."
_WARNING = re.compile(
    r"\b(do not|don't) (touch|step|cross|move)\b|\bstay (where you are|away)\b|\bleave now\b", re.IGNORECASE
)
_MOVE = re.compile(
    r"\b(closer|nearer)\b|\b(move|turn|point|hold|bring|tilt)\b[^.!?]*\b(camera|phone)\b", re.IGNORECASE
)
# "At 5 p.m. today" and "Dr. Smith" go on. "At 5 p.m. Then ..." ends there.
_SENTENCE_END = re.compile(
    r"(?<!\b[ap]\.m)(?<!\b[AP]\.M)(?<!\be\.g)(?<!\bi\.e)(?<!\bDr)(?<!\bMr)(?<!\bMrs)(?<!\bMs)(?<!\bSt)[.!?][\"'\u201d]?(?=\s)"
    r"|(?<=\b[ap]\.m)\.(?=\s+[A-Z])|(?<=\b[AP]\.M)\.(?=\s+[A-Z])"
)
# Gemma likes to end each answer with this sentence. It is said only when it is
# news for the caller.
_SUPPORT = re.compile(
    r"^\W*(please \w+ )?(a|the|your) (human |support )?(support person|person|operator) "
    r"(can|could|may|will be able to) ",
    re.IGNORECASE,
)
_NO_EYES = re.compile(r"\b(can ?not|can't|do not|don't) see\b|\bno picture\b", re.IGNORECASE)
# "The sugar is in the middle box. Do not eat it yet." After the answer to a
# question that is not about eating or taking something, this only disturbs.
_NEEDLESS = re.compile(
    r"^\W*(please )?(do not|don't) (eat|drink|take) [^.!?]{0,30}[.!?]?\W*$", re.IGNORECASE
)
_WANTS_IT = re.compile(
    r"\b(eat|drink|take|taking|taste|swallow|safe|okay|ok|good|still|bad|old|pills?|dose|many|much"
    r"|can i|may i|shall i|should i)\b",
    re.IGNORECASE,
)
# The phone number of an emergency service in the words of Gemma (#2906): we do not know the
# region. The sentence tells the caller to call it, or names it so. "Error 112", "costs 999",
# "extension 112" and a longer phone number are ordinary.
_DIGIT = r"(?:zero|one|two|three|four|five|six|seven|eight|nine|eleven|twelve)"
_WRITTEN = rf"(?:(?:triple|double)[ -]{_DIGIT}|{_DIGIT}(?:[ ,-]+{_DIGIT}){{1,3}})"
_KNOWN = (
    r"(?:911|112|999|000|111|110|113|118|119|100|101|102|108|988|995|9[ .-]1[ .-]1|1[ .-]1[ .-]2|9[ .-]9[ .-]9"
    rf"|{_WRITTEN})(?![ .-]?\d)\b"
)
_TELLS = re.compile(
    r"\b(?:call|calling|dial|dialing)(?:\W+(?:the|number|please|now|immediately))*\W+\d{2,4}(?![ .-]?\d)"
    r"(?=\W*$|\W*[^\w\s]|\s+(?:for|now|immediately|and|or|if|to|right|in|from|as|when|straight|first|then)\b)"
    r"|\b(?:call|calling|called|dial|dialing|ring|contact|text|(?<!your )(?<!the )(?<!my )(?<!a )phone)"
    rf"(?:\W+(?:the|number|to|at|on|or|please|now|immediately|right|away|just|them|police|ambulance)){{0,4}}\W+{_KNOWN}"
    r"|\b(?:emergency|poison|crisis|suicide)\W+(?:\w+\W+){0,2}?(?:numbers?|lines?|hotline|helpline|lifeline|services?|control|center|centre)\b"
    rf"[^.!?]{{0,40}}?(?<!page )(?<!room )(?:\b\d[\d ()-]{{1,15}}\d\b|\b{_WRITTEN}\b)"
    rf"|\b(?:police|ambulance)\b[^.!?]{{0,25}}\bnumbers?\W+(?:is\W+)?{_KNOWN}"
    rf"|{_KNOWN}\W+(?:is|for|as)\W+(?:the|an|your)?\W*(?:\w+\W+)?emergency (?:number|services?)",
    re.IGNORECASE,
)
_ASKS_NUMBER = re.compile(r"\b(?:emergency|police|ambulance|poison)\b.*\b(?:number|call|dial)\b|\b(?:number|call|dial)\b.*\b(?:emergency|police|ambulance|poison)\b", re.IGNORECASE)
_ONLY_NUMBER = re.compile(rf"(?:^|\b(?:is|it's|use|in \w+|or|and)\W+){_KNOWN}", re.IGNORECASE)
_ASKS_PERSON = re.compile(
    r"\b(person|human|someone|somebody|operator|agent|support|connect|transfer|anyone|who)\b", re.IGNORECASE
)


def gives_number(sentence: str, question: str = "") -> bool:
    """Does this sentence of Gemma give the phone number of an emergency service?"""
    if _ASKS_NUMBER.search(question) and _ONLY_NUMBER.search(sentence.strip()):
        return True  # "In Europe it is 112."
    return _TELLS.search(sentence) is not None


class ReplyFilter:
    """Filter for a streamed reply. These sentences are left out:

    - after a warning, a request to move the camera or the phone (``_MOVE``)
    - the routine sentence about a support person: it stays only with
      ``asked_person``, or one time after "I cannot see" with ``support_ok``
    - after the answer, "Do not eat it" if the caller does not want to
      (``wants_it`` is False)
    - after the answer, how to ask for a person, if the caller asked for one in this
      turn (``alerted``): the alert is out

    A sentence with an emergency phone number: ``DECLINED_TEXT`` comes in its place, and
    nothing after it.

    After a false claim, also in the first sentence, agent/claims.py says the truth.

    A sentence goes on when it is complete. The voice waits for that too.
    """

    def __init__(
        self,
        *,
        support_ok: bool = True,
        asked_person: bool = False,
        wants_it: bool = True,
        alerted: bool = False,
        claims: Claims | None = None,
        question: str = "",
    ) -> None:
        self._question = question
        self._declined = False
        self._support_ok = support_ok
        self._asked_person = asked_person
        self._wants_it = wants_it
        self._alerted = alerted
        self._said = ""  # the words of Gemma
        self._spoken = ""  # with the corrections
        self._dropped = False
        self._held = ""
        self._claims = claims or Claims()

    def keep_warnings(self) -> None:
        """There is a danger in this turn: "Do not drink it" is not needless."""
        self._wants_it = True

    def feed(self, text: str) -> str:
        out = ""
        self._held += text
        while match := _SENTENCE_END.search(self._held):
            out += self._check(self._held[: match.end()])
            self._held = self._held[match.end():]
        return out

    def flush(self) -> str:
        held, self._held = self._held, ""
        out = self._check(held) if held.strip() else ""
        if self._declined or (not (self._said + out).strip() and not self._dropped):
            return out
        return out + self._claims.end(self._spoken)

    def lost(self) -> str:
        """The connection is lost: the words that wait here. They can be half of an
        instruction."""
        held, self._held = self._held, ""
        return self._check(held) if held.strip() else ""

    def _check(self, sentence: str) -> str:
        if self._declined:
            return ""
        if gives_number(sentence, self._question):
            self._declined = self._dropped = True
            logger.info("declined code=NUMBER")
            self._said += sentence
            out = f" {DECLINED_TEXT}" if self._spoken.strip() else DECLINED_TEXT
            self._spoken += out
            return out
        if self._said.strip() and not self._stays(sentence):  # the first sentence always stays
            return ""
        out = self._claims.check(sentence, self._said)
        self._dropped = self._dropped or not out
        self._said += sentence
        self._spoken += out
        return out

    def _stays(self, sentence: str) -> bool:
        if _WARNING.search(self._said) and _MOVE.search(sentence):
            logger.info("left out a camera movement after a warning")
            return False
        if _SUPPORT.search(sentence):
            useful = self._asked_person or (
                self._support_ok and _NO_EYES.search(self._said + sentence)
            )
            if not useful or "support person" in self._said:
                return False
        if self._alerted and HOW_TO_ASK.fullmatch(sentence.strip(" \n\"'\u201c\u201d.!")):
            return False  # only if the sentence has nothing else
        return self._wants_it or not _NEEDLESS.search(sentence)


# The caller says that somebody called the emergency number.
_CALLED = re.compile(
    r"(?<!not )(?<!n't )(?<!never )(?<!nobody )(?<!no one )(?<!if i )\b(?:called|phoned|dialed|dialled|on the (?:phone|line) with)"
    r" (?:9-?1-?1|112|999|(?:the |an |for (?:the |an )?)?(?:ambulance|police|fire|emergency|paramedics))"
    r"|\b(?:ambulance|police|paramedics|fire (?:department|brigade)|firefighters) (?:is|are) (?:already |now )?(?:coming|on|here|there)\b",
    re.IGNORECASE,
)
# The caller asks for a text or a picture. The answer can hold the words of a letter.
_READ = re.compile(
    r"\b(?:read|reads|reading|says?|written|letter|label|sign|text|e-?mail|describe|picture|photo|what (?:do|can) you see"
    r"|what(?:'s| is| are) (?:this|that|it|these|those|in|on)(?! (?:going|happening|taking)))\b",
    re.IGNORECASE,
)
_ABOUT_HELP = re.compile(
    r"\balert|\b(?:someone|somebody|anyone|anybody|help|person|they|ambulance)\b[^.!?]*\b(?:coming|come|join|on (?:the|their|its) way)\b",
    re.IGNORECASE,
)


_NOT_REACHED = re.compile(
    r"\b(?:nobody|no one)(?: has| is)? (?:answer|pick|com)|\b(?:not|n't|never) (?:answer|pick|go through|connect|com)|\bbusy\b", re.IGNORECASE
)


def is_called(words: str) -> bool:
    words = words.replace("\u2019", "'")
    return _CALLED.search(words) is not None and _NOT_REACHED.search(words) is None


def asks_to_read(question: str) -> bool:
    question = question.replace("\u2019", "'")
    return _READ.search(question) is not None and _ABOUT_HELP.search(question) is None


def reply_filter(chat_ctx: llm.ChatContext, person: PersonRequest | None = None) -> ReplyFilter:
    """The filter for the answer to the last caller turn of ``chat_ctx``. ``person`` knows
    more about an alert than the texts: its result can wait for this answer."""
    said_before = picture = called = False
    question = heard = ""
    earlier = earlier_alert(chat_ctx)
    for item in chat_ctx.items:
        if not isinstance(item, llm.ChatMessage):
            continue
        if item.role == "assistant":
            text = item.text_content or ""
            # Not after "I sent an alert to one support person": the caller did not hear
            # yet that such a person can look at something for them.
            if is_own_text(text):
                heard += f" {text}"
            said_before = said_before or ("support person" in text and not is_own_text(text))
        elif item.role == "user":
            question = item.text_content or ""
            called = called or is_called(question)
            picture = any(isinstance(c, llm.ImageContent) for c in item.content)

    def asked() -> bool:
        return alerted if person is None else person.is_open(question)

    def alert() -> Alert:
        told = Alert.SENT if alert_went_out(chat_ctx) else Alert.NO
        return told if person is None else max(told, person.alert)

    alerted = find_wish(question, earlier)[0] is Wish.YES
    return ReplyFilter(
        support_ok=not (said_before or picture),
        asked_person=bool(_ASKS_PERSON.search(question)),
        wants_it=bool(_WANTS_IT.search(question)),
        alerted=alerted,
        claims=Claims(
            asked=asked,
            earlier=earlier,
            alert=alert,
            picture=picture,
            on=not asks_to_read(question),
            called=called,
            heard=heard,
            requested=appointment.is_sent(chat_ctx.items),
        ),
        question=question,
    )


def make_client(
    *, base_url: str, api_key: str, uds: str | None = None, timeout: float = 30.0
) -> openai_sdk.AsyncClient:
    """OpenAI-compatible client, through a Unix socket when ``uds`` is set.

    The socket is the VM end of the SSH tunnel from gx10
    (scripts/gemma/tunnel.sh). No TCP port is open for Gemma.
    """
    transport = httpx.AsyncHTTPTransport(uds=uds) if uds else None
    return openai_sdk.AsyncClient(
        base_url=base_url,
        api_key=api_key,
        max_retries=0,
        http_client=httpx.AsyncClient(
            transport=transport,
            timeout=httpx.Timeout(timeout, connect=3.0),
            trust_env=False,  # no proxy from the environment
        ),
    )


def newest_picture_only(chat_ctx: llm.ChatContext) -> llm.ChatContext:
    """A copy with only the newest picture. An old picture can be out of date,
    and the server refuses a request with too many pictures."""
    copy = chat_ctx.copy()
    found = False
    for i in range(len(copy.items) - 1, -1, -1):
        item = copy.items[i]
        if not isinstance(item, llm.ChatMessage):
            continue
        if not any(isinstance(c, llm.ImageContent) for c in item.content):
            # A caller turn without a picture also makes older pictures old.
            found = found or item.role == "user"
            continue
        if found:
            kept = [c for c in item.content if not isinstance(c, llm.ImageContent)]
            copy.items[i] = item.model_copy(update={"content": kept})
        found = True
    return copy


def refused(exc: BaseException) -> bool:
    """Gemma works, but does not accept this request (for example: too long)."""
    return getattr(exc, "status_code", None) in (400, 413, 422)


async def _ask(ctx, model, seconds: float, *, picture: bool) -> str:
    async def read() -> str:
        text = ""
        async with model.chat(
            chat_ctx=ctx, conn_options=APIConnectOptions(max_retry=0, timeout=seconds)
        ) as stream:
            async for chunk in stream:
                if chunk.delta and chunk.delta.content:
                    text += chunk.delta.content
                    if plan.is_enough(text, picture=picture):
                        break
        return text

    return await asyncio.wait_for(read(), timeout=seconds)


def _by_patterns(words: str) -> plan.Plan:
    """Without a usable plan."""
    if outage.is_emergency(words):
        return plan.Plan("EMERGENCY")
    return plan.Plan("RISKY" if hints.is_risky(words) else "NONE")


class GuardedLLM(llm.LLM):
    """``inner`` with a time limit and a spoken message. ``inner=None``: no
    usable LLM is configured, so each turn gets the message."""

    def __init__(
        self,
        inner: llm.LLM | None,
        *,
        first_token_seconds: float = 4.0,
        gap_seconds: float = 6.0,
        probe: Callable[[], Awaitable[None]] | None = None,
        probe_seconds: float = 5.0,
        on_down: Callable[[str], None] | None = None,
        on_up: Callable[[], None] | None = None,
        on_refused: Callable[[str], None] | None = None,
        planner: llm.LLM | None = None,
        plan_seconds: float = 1.2,
    ) -> None:
        super().__init__()
        self._planner = planner
        self._plan_seconds = plan_seconds
        self._inner = inner
        self._first = first_token_seconds
        self._gap = gap_seconds
        self._probe = probe
        self._probe_seconds = probe_seconds
        self._on_down = on_down
        self._on_up = on_up
        self._on_refused = on_refused
        self._refused = False
        self.person_request: PersonRequest | None = None  # main.py sets it
        self._down = False
        self._probe_task: asyncio.Task | None = None
        self._message_since: float | None = None
        if inner is not None:
            inner.on("metrics_collected", self._forward_metrics)

    @property
    def model(self) -> str:
        return self._inner.model if self._inner else "none"

    @property
    def provider(self) -> str:
        return "self-hosted"

    @property
    def available(self) -> bool:
        return self._inner is not None and not self._down

    def _forward_metrics(self, *args, **kwargs) -> None:
        self.emit("metrics_collected", *args, **kwargs)

    def prewarm(self, **kwargs) -> None:
        if self._inner is not None:
            self._inner.prewarm(**kwargs)

    def chat(
        self,
        *,
        chat_ctx: llm.ChatContext,
        tools: list | None = None,
        conn_options: APIConnectOptions = DEFAULT_API_CONNECT_OPTIONS,
        **kwargs,
    ) -> llm.LLMStream:
        return _GuardedStream(
            self, chat_ctx=chat_ctx, tools=tools or [], conn_options=conn_options, extra=kwargs
        )

    async def is_emergency(self, turns: list) -> bool:
        """Are the caller's last words about an emergency? For an answer that the LLM does not get."""
        ctx = llm.ChatContext(turns)
        request = plan.request(ctx)
        if request is None:
            return False
        words = outage.last_words(ctx)
        found = await self.plan(request, words, picture=False) if self.available else _by_patterns(words)
        return found.code == "EMERGENCY"

    async def plan(self, request: llm.ChatContext, words: str, *, picture: bool) -> plan.Plan:
        """The kind of the question (agent/plan.py)."""
        if self._planner is None:
            return _by_patterns(words)
        try:
            line = await _ask(request, self._planner, self._plan_seconds, picture=picture)
        except Exception as exc:  # noqa: BLE001
            logger.warning("no plan for this answer: %s", type(exc).__name__)
            return _by_patterns(words)
        parsed = plan.parse(line, picture=picture)
        if parsed is None:
            logger.warning("the plan is not usable")
            return _by_patterns(words)
        logger.debug("plan code %s", parsed.code)
        return parsed

    def message(self, chat_ctx: llm.ChatContext) -> str:
        now = asyncio.get_running_loop().time()
        if self._message_since is None:
            self._message_since = now
        return outage.unavailable(chat_ctx, still=now - self._message_since > _REPEAT_AFTER_S)

    def mark_down(self, code: str) -> None:
        if self._down:
            return
        self._down = True
        logger.error("llm_down model=%s code=%s", self.model, code)
        if self._on_down is not None:
            self._on_down(code)
        if self._probe is not None and self._inner is not None:
            self._probe_task = asyncio.create_task(self._wait_until_up())

    def mark_refused(self, code: str) -> None:
        """Also the short request was refused. One entry in the failure log until a
        request works again."""
        if self._on_refused is not None and not self._refused:
            self._on_refused(code)
        self._refused = True

    async def _wait_until_up(self) -> None:
        while True:
            await asyncio.sleep(self._probe_seconds)
            try:
                await asyncio.wait_for(self._probe(), timeout=self._first)
            except Exception as exc:  # noqa: BLE001
                logger.debug("llm still down: %s", type(exc).__name__)
                continue
            self._down = False
            self._message_since = None
            logger.info("llm_up model=%s", self.model)
            if self._on_up is not None:
                self._on_up()
            return

    async def aclose(self) -> None:
        task, self._probe_task = self._probe_task, None
        if task is not None:
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task
        if self._inner is not None:
            self._inner.off("metrics_collected", self._forward_metrics)
            await self._inner.aclose()


class _GuardedStream(llm.LLMStream):
    def __init__(self, guard: GuardedLLM, *, chat_ctx, tools, conn_options, extra) -> None:
        super().__init__(guard, chat_ctx=chat_ctx, tools=tools, conn_options=conn_options)
        self._guard = guard
        self._extra = extra

    def _say(self, text: str) -> None:
        self._event_ch.send_nowait(
            llm.ChatChunk(id="guard", delta=llm.ChoiceDelta(role="assistant", content=text))
        )

    async def _plan(self, request: llm.ChatContext, words: str, *, picture: bool) -> plan.Plan:
        return await self._guard.plan(request, words, picture=picture)

    async def _decide(self, ctx: llm.ChatContext) -> tuple[str | None, str | None]:
        """(fixed text, rule): a text that the caller hears in place of an answer of
        Gemma, or the rule for that answer."""
        request = plan.request(ctx)
        if request is None:
            return None, None  # no caller turn waits, for example the greeting
        risk = plan.risk(self._chat_ctx.items)
        words = outage.last_words(ctx)
        answers = {
            "no": plan.RISK_NO, "unsure": plan.RISK_NO, "repeat": plan.RISK_REPEAT,
            "sentence": plan.RISK_REPEAT, "again": plan.RISK_QUESTION if risk.times < 2 else plan.RISK_NO,
        }  # fmt: skip
        # The plan took the sentence for an emergency. All other words need the plan.
        if (risk.says == "yes" or plan.has_sentence(words)) and not outage.is_emergency(words):
            if risk.says in answers:
                logger.info("risk %s code=RISKY", risk.says)
                return answers[risk.says], None
            return None, plan.risk_rule(risk) if risk.accepted else None
        picture = any(isinstance(c, llm.ImageContent) for c in request.items[-1].content)
        found = await self._plan(request, words, picture=picture)
        if found.code == "EMERGENCY":
            logger.info("declined code=EMERGENCY")
            return plan.DECLINED_TEXT, None
        if risk.says in answers:
            logger.info("risk %s code=RISKY", risk.says)
            return answers[risk.says], None
        if risk.says == "why":
            return None, plan.why_rule(risk)
        pattern = hints.rule_for(words, picture=picture)
        # "What does the label say?" is no wish to take it.
        if hints.is_reading(pattern) and found.code in ("RISKY", "FOOD"):
            return None, pattern
        if found.code == "MONEY" and appointment.asks_contact(ctx.items, words):
            found = plan.Plan("NONE")  # we asked for this number
        if found.code == "RISKY":
            if risk.accepted:
                return None, plan.risk_rule(risk)
            if risk.says in ("person", "maybe"):  # the alert goes out (person_request.py)
                return None, plan.not_accepted(risk)
            if risk.times >= 2:  # no loop
                return plan.RISK_NO, None
            logger.info("risk question code=RISKY")
            return plan.RISK_QUESTION, None
        return None, plan.rule(found) or plan.not_accepted(risk) or pattern

    async def _run(self) -> None:
        guard = self._guard
        if guard._inner is None:
            guard.mark_down("not_configured")
        if not guard.available:
            self._say(guard.message(self._chat_ctx))
            return

        self._sent = False
        self._words = ReplyFilter()
        try:
            async with asyncio.timeout(_TOTAL_S):
                for limit in (None, SMALL_TOKENS):
                    ctx = newest_picture_only(self._chat_ctx)
                    ctx = fit(ctx) if limit is None else fit(ctx, limit)
                    try:
                        done = await self._answer(ctx)
                        break
                    except Exception as exc:
                        if self._sent or not refused(exc):
                            raise
                        code = type(exc).__name__
                        logger.error("llm_refused model=%s code=%s", guard.model, code)
                else:
                    guard.mark_refused(code)
                    # No outage: the next turn is tried again.
                    self._say(outage.NOT_ACCEPTED)
                    return
            if done:
                guard._refused = False
                return
            code = "empty_reply"
        except Exception as exc:  # noqa: BLE001
            # Class name only: an error text can hold the caller's words.
            code = type(exc).__name__
        guard.mark_down(code)
        if self._sent:
            self._say(f"{self._words.lost()} {outage.CUT_OFF}")
        else:
            self._say(guard.message(self._chat_ctx))

    async def _answer(self, ctx: llm.ChatContext) -> bool:
        """One request to Gemma. False: it gave no text."""
        guard = self._guard
        words = self._words = reply_filter(self._chat_ctx, guard.person_request)
        text, rule = await self._decide(ctx)
        if text is not None:
            self._say(text)
            self._sent = True
            return True
        if rule is not None:
            words.keep_warnings()
        if about_request := appointment.rule(ctx.items):
            rule = f"{rule} {about_request}" if rule else about_request
        stream = guard._inner.chat(
            chat_ctx=with_rule(ctx, rule),
            tools=self._tools,
            conn_options=APIConnectOptions(max_retry=0, timeout=guard._first),
            **self._extra,
        )
        async with stream:
            chunks = aiter(stream)
            while True:
                limit = guard._gap if self._sent else guard._first
                try:
                    chunk = await asyncio.wait_for(anext(chunks), timeout=limit)
                except StopAsyncIteration:
                    break
                if chunk.delta and (chunk.delta.content or chunk.delta.tool_calls):
                    self._sent = True
                if chunk.delta and chunk.delta.content:
                    chunk.delta.content = words.feed(chunk.delta.content)
                self._event_ch.send_nowait(chunk)
        if self._sent and (rest := words.flush()):
            self._say(rest)
        return self._sent

    async def _metrics_monitor_task(self, event_aiter) -> None:
        # ``inner`` reports its own metrics; they are forwarded.
        async for _ in event_aiter:
            pass
