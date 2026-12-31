"""STT / LLM / TTS factories for the support agent and the translation worker.

An STT or TTS setting is either a LiveKit Inference ID -- ``deepgram/nova-3:en``,
``deepgram/aura-2:athena`` -- billed against the LiveKit Cloud credit, or a
``local:`` ID for a self-hosted model (no quota). The LLM is always ``local:``:
the AI is our own Gemma, and no code path can call an outside LLM (#2634).

    STT  local:<model>[:<language>]   local speech server (LOCAL_STT_URL), see local_speech/
    LLM  local:<model>                OpenAI-compatible server such as vLLM (LOCAL_LLM_URL)
    TTS  local:<model>[:<voice>]      local speech server (LOCAL_TTS_URL)

The local test environment (scripts/testenv/) runs everything with ``local:``
models against a self-hosted LiveKit server.
"""

from __future__ import annotations

import ipaddress
import logging
from collections.abc import Callable
from typing import TYPE_CHECKING, Any
from urllib.parse import urlsplit

from livekit.agents import DEFAULT_API_CONNECT_OPTIONS, inference, llm, stt, tts

from .dummy_tts import ToneTTS
from .local_stt import PREFIX, from_spec

if TYPE_CHECKING:
    from .config import AgentSettings
    from .gemma import GuardedLLM

logger = logging.getLogger("support-agent")

TAILNET = ipaddress.ip_network("100.64.0.0/10")


def is_local(spec: str) -> bool:
    return spec.startswith(PREFIX)


def vad():
    from livekit.plugins import silero

    return silero.VAD.load()


def make_stt(
    spec: str, settings: AgentSettings, *, streaming: bool = False, **inference_kwargs: Any
) -> stt.STT:
    """``streaming=True`` for code that calls ``.stream()`` itself: a local
    (utterance-at-a-time) STT is then wrapped with a VAD. ``AgentSession`` does
    that wrapping on its own when given a ``vad``."""
    local = from_spec(spec, settings.local_stt_url, settings.local_stt_api_key)
    if local is None:
        return inference.STT(model=spec, **inference_kwargs)
    if streaming:
        return stt.StreamAdapter(stt=local, vad=vad())
    return local


def make_llm(spec: str, settings: AgentSettings) -> llm.LLM:
    """Only self-hosted models. Raises for each other ID, so that a wrong
    setting can not send a call to an outside LLM."""
    if not is_local(spec):
        raise ValueError(f"LLM_MODEL must be a {PREFIX} model (#2634)")
    return _local_llm(spec, settings, _llm_client(settings))


def _llm_client(settings: AgentSettings):
    from .gemma import make_client

    host = urlsplit(settings.local_llm_url).hostname or ""
    if not settings.local_llm_uds and not _is_private_host(host):
        raise ValueError("LOCAL_LLM_URL must be a loopback, private or tailnet address (#2634)")
    return make_client(
        base_url=settings.local_llm_url,
        api_key=settings.local_llm_api_key or "local",
        uds=settings.local_llm_uds,
    )


def _is_private_host(host: str) -> bool:
    if host == "localhost":
        return True
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        return False  # a name can resolve to an outside host
    return address.is_private or address.is_loopback or address in TAILNET


def _local_llm(
    spec: str, settings: AgentSettings, client, *, max_tokens=None, temperature=None
) -> llm.LLM:
    from livekit.plugins import openai

    return openai.LLM(
        model=spec[len(PREFIX):],
        client=client,
        max_completion_tokens=max_tokens or settings.llm_max_tokens,
        temperature=settings.llm_temperature if temperature is None else temperature,
        # Gemma 4: answer at once, without a thinking part.
        extra_body={"chat_template_kwargs": {"enable_thinking": False}},
    )


def make_agent_llm(
    settings: AgentSettings,
    *,
    on_down: Callable[[str], None] | None = None,
    on_up: Callable[[], None] | None = None,
    on_refused: Callable[[str], None] | None = None,
) -> GuardedLLM:
    """LLM of the support agent, with a spoken message while Gemma is down.
    A wrong setting also gives the message: the call must not be silent."""
    from . import plan, reason
    from .gemma import GuardedLLM

    options = {
        "first_token_seconds": settings.llm_first_token_seconds,
        "probe_seconds": settings.llm_probe_seconds,
        "on_down": on_down,
        "on_up": on_up,
        "on_refused": on_refused,
    }
    spec = settings.llm_model
    try:
        if not is_local(spec):
            raise ValueError(f"LLM_MODEL must be a {PREFIX} model (#2634)")
        client = _llm_client(settings)
    except ValueError as exc:
        logger.error("no usable LLM: %s", exc)
        return GuardedLLM(None, **options)

    async def probe() -> None:
        await client.chat.completions.create(
            model=spec[len(PREFIX):],
            messages=[{"role": "user", "content": "Say OK."}],
            max_tokens=1,
        )

    planner = None
    if settings.llm_plan:
        planner = _local_llm(spec, settings, client, max_tokens=plan.MAX_TOKENS, temperature=0.0)
    thinker = None
    if settings.llm_plan and settings.llm_think:
        thinker = _local_llm(spec, settings, client, max_tokens=reason.MAX_TOKENS, temperature=0.0)
    return GuardedLLM(
        _local_llm(spec, settings, client),
        probe=probe,
        planner=planner,
        plan_seconds=settings.llm_plan_seconds,
        thinker=thinker,
        think_seconds=settings.llm_think_seconds,
        **options,
    )


def _local_tts_class():
    """``openai.TTS`` that reads the plain audio response.

    The plugin asks for an SSE stream (``stream_format="sse"``) for every model
    name except tts-1 / tts-1-hd. The local speech server answers with plain
    PCM, so the SSE parser found no audio ("no audio frames were pushed").
    """
    from livekit.plugins import openai
    from livekit.plugins.openai.tts import AudioChunkedStream

    class LocalTTS(openai.TTS):
        def synthesize(self, text, *, conn_options=DEFAULT_API_CONNECT_OPTIONS):
            return AudioChunkedStream(tts=self, input_text=text, conn_options=conn_options)

    return LocalTTS


def make_tts(spec: str, settings: AgentSettings) -> tts.TTS:
    if not is_local(spec):
        return inference.TTS(model=spec)

    model, _, voice = spec[len(PREFIX):].partition(":")
    return _local_tts_class()(
        model=model,
        voice=voice or "af_heart",
        base_url=settings.local_tts_url.rstrip("/") + "/v1",
        api_key=settings.local_stt_api_key or "local",
        response_format="pcm",  # raw 24 kHz 16-bit mono
    )


def make_agent_tts(
    settings: AgentSettings, *, session_id: str, on_failed: Callable[[], None] | None = None
) -> tts.TTS:
    """TTS for the support agent: real speech, with tones while it fails.

    Without the fallback, a TTS failure (provider error, used-up inference
    credit) closes the ``AgentSession`` after a few replies, and the text
    replies stop too. With it, the reply text still reaches the transcript, the
    caller hears a tone, and the adapter tries the real voice again in the
    background after each reply.
    """
    if settings.use_dummy_tts:
        logger.warning("speech output is off (USE_DUMMY_TTS): session=%s hears tones", session_id)
        return ToneTTS()

    speech = make_tts(settings.tts_model, settings)
    adapter = tts.FallbackAdapter([speech, ToneTTS()], max_retry_per_tts=1)

    @adapter.on("tts_availability_changed")
    def _on_change(ev: tts.AvailabilityChangedEvent) -> None:
        if ev.tts is not speech:
            return
        if ev.available:
            logger.info("tts_recovered session=%s model=%s", session_id, settings.tts_model)
        else:
            logger.error(
                "tts_failed session=%s model=%s: the caller hears tones until it recovers",
                session_id,
                settings.tts_model,
            )
            if on_failed is not None:
                on_failed()

    return adapter
