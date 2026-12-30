"""The LLM of the support agent: self-hosted Gemma, and nothing else (#2634).

Decision of the project owner (2026-12-30): the AI is Gemma on our own machine
(gx10). When it does not answer, the caller hears a spoken message and the call
goes on. There is no fallback to an outside LLM.

``GuardedLLM`` wraps the Gemma client:

- No first token in ``llm_first_token_seconds``, or a connection error: the
  reply is a fixed sentence. It goes through the normal reply path, so it is
  spoken and it is in the transcript. ``AgentSession`` sees no error (three LLM
  errors in a row would close the session).
- When the caller tells about a danger, the advice for it comes first
  (agent/outage.py, #2752).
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

from . import hints, outage, plan
from .fit import SMALL_TOKENS, fit
from .hints import with_rule
from .person_request import is_own_text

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
_SENTENCE_END = re.compile(r"[.!?][\"'\u201d]?(?=\s)")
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
_KEEPS_PHONE = re.compile(r"\bstay on (the|this) (line|phone|call)( with me)?\W*$", re.IGNORECASE)
_ASKS_PERSON = re.compile(
    r"\b(person|human|someone|somebody|operator|agent|support|connect|transfer|anyone|who)\b", re.IGNORECASE
)


class ReplyFilter:
    """Filter for a streamed reply. Three kinds of sentences are left out:

    - after a warning, a request to move the camera or the phone (``_MOVE``)
    - the routine sentence about a support person: it stays only with
      ``asked_person``, or one time after "I cannot see" with ``support_ok``
    - after the answer, "Do not eat it" if the caller does not want to
      (``wants_it`` is False)

    Text goes on as soon as it can not be such a sentence: the first sentence
    without a delay, later ones when they are complete.
    """

    def __init__(
        self, *, support_ok: bool = True, asked_person: bool = False, wants_it: bool = True
    ) -> None:
        self._support_ok = support_ok
        self._asked_person = asked_person
        self._wants_it = wants_it
        self._said = ""
        self._held = ""
        self._first_done = False

    def keep_warnings(self) -> None:
        """There is a danger in this turn: "Do not drink it" is not needless."""
        self._wants_it = True

    def feed(self, text: str) -> str:
        out = ""
        self._held += text
        if not self._first_done:
            match = _SENTENCE_END.search(self._held)
            if match is None:
                out, self._held = self._held, ""
                self._said += out
                # The end of the sentence can be at the end of this piece.
                self._first_done = bool(re.search(r"[.!?][\"'\u201d]?\s*$", self._said))
                return out
            out, self._held = self._held[: match.end()], self._held[match.end():]
            self._said += out
            self._first_done = True
        while match := _SENTENCE_END.search(self._held):
            out += self._check(self._held[: match.end()])
            self._held = self._held[match.end():]
        return out

    def flush(self) -> str:
        held, self._held = self._held, ""
        return self._check(held) if held.strip() else ""

    def _check(self, sentence: str) -> str:
        if _WARNING.search(self._said) and _MOVE.search(sentence):
            logger.info("left out a camera movement after a warning")
            return ""
        if _SUPPORT.search(sentence):
            useful = self._asked_person or (
                self._support_ok and _NO_EYES.search(self._said + sentence)
            )
            if not useful or "support person" in self._said:
                return ""
        if _KEEPS_PHONE.search(sentence):
            return ""  # they need the phone for the emergency call
        if not self._wants_it and _NEEDLESS.search(sentence):
            return ""
        self._said += sentence
        return sentence


def reply_filter(chat_ctx: llm.ChatContext) -> ReplyFilter:
    """The filter for the answer to the last caller turn of ``chat_ctx``."""
    said_before = picture = False
    question = ""
    for item in chat_ctx.items:
        if not isinstance(item, llm.ChatMessage):
            continue
        if item.role == "assistant":
            text = item.text_content or ""
            # Not after "I sent an alert to one support person": the caller did not hear
            # yet that such a person can look at something for them.
            said_before = said_before or ("support person" in text and not is_own_text(text))
        elif item.role == "user":
            question = item.text_content or ""
            picture = any(isinstance(c, llm.ImageContent) for c in item.content)
    return ReplyFilter(
        support_ok=not (said_before or picture),
        asked_person=bool(_ASKS_PERSON.search(question)),
        wants_it=bool(_WANTS_IT.search(question)),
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


# Codes with an order to go or to stand still.
_WRONG_FOR_ATTACK = ("FIRE", "MOVE", "MOVE_NOW", "HOLD", "RISK")


def _last_words(chat_ctx: llm.ChatContext) -> str:
    for item in reversed(chat_ctx.items):
        if isinstance(item, llm.ChatMessage) and item.role == "user":
            return next((c for c in item.content if isinstance(c, str)), "")
    return ""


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

    async def _ask(self, ctx, model, seconds: float) -> str:
        async def read() -> str:
            text = ""
            async with model.chat(
                chat_ctx=ctx, conn_options=APIConnectOptions(max_retry=0, timeout=seconds)
            ) as stream:
                async for chunk in stream:
                    if chunk.delta and chunk.delta.content:
                        text += chunk.delta.content
                        if plan.is_enough(text):
                            break
            return text

        return await asyncio.wait_for(read(), timeout=seconds)

    @staticmethod
    def _without_plan(ctx: llm.ChatContext) -> str:
        """A failed plan must not cost safety: all rules in one text. Only for a
        dangerous person, medicine, food and normal questions one rule is better."""
        if outage.names_attacker(_last_words(ctx)):
            return plan.RULES["THREAT"]
        found = hints.rule_of(ctx)
        if found in (hints.TAKE, hints.EAT) or hints.is_normal(found):
            return found
        return plan.FALLBACK

    async def _plan(self, ctx: llm.ChatContext) -> str | None:
        """The rule for this answer (agent/plan.py). None: use the patterns."""
        request = plan.request(ctx) if self._guard._planner is not None else None
        if request is None:
            return None
        picture = any(isinstance(c, llm.ImageContent) for c in request.items[-1].content)
        try:
            line = await self._ask(
                request, self._guard._planner, self._guard._plan_seconds
            )
        except Exception as exc:  # noqa: BLE001
            logger.warning("no plan for this answer: %s", type(exc).__name__)
            return self._without_plan(ctx)
        parsed = plan.parse(line, picture=picture)
        if parsed is None:
            logger.warning("the plan is not usable")
            return self._without_plan(ctx)
        logger.debug("plan code %s", parsed[0])
        # "Leave now", "stand still" or "stay there" can be wrong for a break-in.
        if parsed[0] in _WRONG_FOR_ATTACK and outage.names_attacker(_last_words(ctx)):
            return plan.RULES["THREAT"]
        found = hints.rule_of(ctx)
        # "What does the label say?" is no wish to take it.
        if parsed[0] in ("PILLS", "FOOD", "HOWTO") and hints.is_normal(found):
            return found
        # With a picture, a danger that the patterns find is not made normal.
        if picture and found and not hints.is_normal(found) and parsed[0] in ("NONE", "HOWTO"):
            return found
        return plan.rule(parsed)

    async def _run(self) -> None:
        guard = self._guard
        if guard._inner is None:
            guard.mark_down("not_configured")
        if not guard.available:
            self._say(guard.message(self._chat_ctx))
            return

        self._sent = False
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
                    self._say(outage.with_advice(self._chat_ctx, outage.NOT_ACCEPTED))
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
            self._say(" " + outage.with_advice(self._chat_ctx, outage.CUT_OFF))
        else:
            self._say(guard.message(self._chat_ctx))

    async def _answer(self, ctx: llm.ChatContext) -> bool:
        """One request to Gemma. False: it gave no text."""
        guard = self._guard
        words = reply_filter(self._chat_ctx)
        rule = await self._plan(ctx)
        if rule is not None:
            words.keep_warnings()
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
