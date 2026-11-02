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

from typing import TYPE_CHECKING, Any

from livekit.agents import inference, llm, stt, tts

from .local_stt import PREFIX, from_spec

if TYPE_CHECKING:
    from .config import AgentSettings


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


def make_tts(spec: str, settings: AgentSettings) -> tts.TTS:
    if not is_local(spec):
        return inference.TTS(model=spec)
    from livekit.plugins import openai

    model, _, voice = spec[len(PREFIX):].partition(":")
    return openai.TTS(
        model=model,
        voice=voice or "af_heart",
        base_url=settings.local_tts_url.rstrip("/") + "/v1",
        api_key=settings.local_stt_api_key or "local",
        response_format="pcm",  # raw 24 kHz 16-bit mono
    )
