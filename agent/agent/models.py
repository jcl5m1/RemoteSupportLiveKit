"""STT / LLM / TTS factories for the support agent and the translation worker.

A model setting is either a LiveKit Inference ID -- ``deepgram/nova-3:en``,
``moonshotai/kimi-k2.6``, ``deepgram/aura-2:athena`` -- billed against the
LiveKit Cloud credit, or a ``local:`` ID for a self-hosted model (no quota):

    STT  local:<model>[:<language>]   local speech server (LOCAL_STT_URL), see local_speech/
    LLM  local:<model>                OpenAI-compatible server such as vLLM (LOCAL_LLM_URL)
    TTS  local:<model>[:<voice>]      local speech server (LOCAL_TTS_URL)

The local test environment (scripts/testenv/) runs everything with ``local:``
models against a self-hosted LiveKit server.
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from typing import TYPE_CHECKING, Any

from livekit.agents import DEFAULT_API_CONNECT_OPTIONS, inference, llm, stt, tts

from .dummy_tts import ToneTTS
from .local_stt import PREFIX, from_spec

if TYPE_CHECKING:
    from .config import AgentSettings

logger = logging.getLogger("support-agent")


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


def make_llm(spec: str, settings: AgentSettings, **inference_kwargs: Any) -> llm.LLM:
    if not is_local(spec):
        return inference.LLM(model=spec, **inference_kwargs)
    from livekit.plugins import openai

    return openai.LLM(
        model=spec[len(PREFIX):],
        base_url=settings.local_llm_url,
        api_key=settings.local_llm_api_key or "local",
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
