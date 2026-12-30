"""Speech output of the support agent: real TTS with a tone fallback (#2620)."""

from __future__ import annotations

import asyncio
import logging

import pytest
from livekit.agents import Agent, AgentSession, APIConnectionError, llm, tts
from livekit.agents.voice.io import AudioOutput, AudioOutputCapabilities

from agent import models
from agent.config import AgentSettings
from agent.dummy_tts import ToneTTS


def _settings(**kw) -> AgentSettings:
    return AgentSettings(
        _env_file=None,
        livekit_url="ws://x",
        livekit_api_key="k",
        livekit_api_secret="s",
        service_api_key="s",
        **kw,
    )


class _BrokenStream(tts.SynthesizeStream):
    async def _run(self, output_emitter) -> None:
        self._tts.calls += 1
        raise APIConnectionError("inference credit used up", retryable=False)


class _BrokenTTS(tts.TTS):
    def __init__(self) -> None:
        super().__init__(
            capabilities=tts.TTSCapabilities(streaming=True), sample_rate=24000, num_channels=1
        )
        self.calls = 0

    def synthesize(self, text, *, conn_options=None):
        raise NotImplementedError

    def stream(self, *, conn_options):
        return _BrokenStream(tts=self, conn_options=conn_options)


class _ReplyStream(llm.LLMStream):
    async def _run(self) -> None:
        self._event_ch.send_nowait(
            llm.ChatChunk(
                id="1", delta=llm.ChoiceDelta(role="assistant", content="It is a red button.")
            )
        )


class _ReplyLLM(llm.LLM):
    def chat(self, *, chat_ctx, tools=None, conn_options, **kwargs):
        return _ReplyStream(self, chat_ctx=chat_ctx, tools=tools or [], conn_options=conn_options)


class _Speaker(AudioOutput):
    """Counts the audio and reports it as played at once."""

    def __init__(self) -> None:
        super().__init__(
            label="test", capabilities=AudioOutputCapabilities(pause=False), sample_rate=24000
        )
        self.total = 0.0
        self._segment = 0.0

    async def capture_frame(self, frame) -> None:
        await super().capture_frame(frame)
        self.total += frame.duration
        self._segment += frame.duration

    def flush(self) -> None:
        super().flush()
        if self._segment:
            self.on_playback_finished(playback_position=self._segment, interrupted=False)
            self._segment = 0.0

    def clear_buffer(self) -> None:
        self.flush()


def test_real_speech_is_the_default(monkeypatch) -> None:
    monkeypatch.delenv("USE_DUMMY_TTS", raising=False)
    monkeypatch.setenv("LIVEKIT_API_KEY", "k")
    monkeypatch.setenv("LIVEKIT_API_SECRET", "s")
    adapter = models.make_agent_tts(_settings(), session_id="s1")
    assert isinstance(adapter, tts.FallbackAdapter)
    speech, fallback = adapter._tts_instances
    assert (speech._opts.model, speech._opts.voice) == ("deepgram/aura-2", "athena")
    assert isinstance(fallback, ToneTTS)


def test_tones_only_when_asked() -> None:
    assert isinstance(
        models.make_agent_tts(_settings(use_dummy_tts=True), session_id="s1"), ToneTTS
    )


@pytest.mark.asyncio
async def test_call_goes_on_when_speech_fails(monkeypatch, caplog) -> None:
    """More failed replies than AgentSession tolerates: text and tones still flow."""
    broken = _BrokenTTS()
    monkeypatch.setattr(models, "make_tts", lambda spec, settings: broken)
    speaker = _Speaker()
    texts: list[str] = []
    closed: list[object] = []
    reported: list[bool] = []

    with caplog.at_level(logging.INFO, logger="support-agent"):
        session = AgentSession(
            llm=_ReplyLLM(),
            tts=models.make_agent_tts(
                _settings(), session_id="s1", on_failed=lambda: reported.append(True)
            ),
        )
        session.output.audio = speaker
        session.on("close", closed.append)
        session.on(
            "conversation_item_added", lambda ev: texts.append(getattr(ev.item, "text_content", ""))
        )
        await session.start(agent=Agent(instructions="x"))
        for _ in range(5):
            before = speaker.total
            await asyncio.wait_for(session.generate_reply(user_input="hi"), timeout=20)
            assert speaker.total > before
        assert not closed
        await session.aclose()

    assert texts.count("It is a red button.") == 5
    assert broken.calls > 1  # it tries the real voice again
    failed = [r for r in caplog.records if r.getMessage().startswith("tts_failed session=s1")]
    assert len(failed) == 1
    assert reported == [True]
