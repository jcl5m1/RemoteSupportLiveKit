"""Local TTS through the OpenAI plugin (agent/models.py)."""

from __future__ import annotations

import pytest


@pytest.mark.asyncio
async def test_local_tts_reads_plain_audio_response() -> None:
    """The local speech server sends plain PCM, not an SSE stream."""
    from livekit.plugins.openai.tts import AudioChunkedStream

    from agent import models

    class _S:
        local_tts_url = "http://127.0.0.1:9"
        local_stt_api_key = None

    tts = models.make_tts("local:kokoro:af_heart", _S())
    stream = tts.synthesize("hello")
    try:
        assert isinstance(stream, AudioChunkedStream)
    finally:
        await stream.aclose()
