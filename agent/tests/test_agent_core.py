"""Unit tests for Phase 2 agent worker core."""

from __future__ import annotations

import inspect
import os
from typing import Any

import pytest
from livekit import agents, rtc
from livekit.agents import AgentSession, UserInputTranscribedEvent, llm

from agent.main import SupportAgent, _wire_transcript_sources, start_options
from agent.state import AgentMode, SessionState


class _FakeSink:
    def __init__(self) -> None:
        self.emitted: list[dict] = []

    def emit(self, **kwargs) -> None:
        self.emitted.append(kwargs)


def _settings() -> Any:
    # Minimal settings stand-in for tests that only need wake phrases.
    class _S:
        wake_phrases = ("hey assistant", "hey agent", "assistant,", "hey ai")

    return _S()


@pytest.fixture(autouse=True)
def _dummy_env():
    """Prevent pydantic-settings from failing during import-time construction."""
    os.environ.setdefault("LIVEKIT_URL", "wss://fake")
    os.environ.setdefault("LIVEKIT_API_KEY", "key")
    os.environ.setdefault("LIVEKIT_API_SECRET", "secret")
    os.environ.setdefault("SERVICE_API_KEY", "svc")


async def _turn(text: str) -> llm.ChatMessage:
    return llm.ChatMessage(role="user", content=[text])


@pytest.mark.asyncio
async def test_assisted_mode_silences_without_direct_address(monkeypatch):
    monkeypatch.setattr("agent.main.get_agent_settings", _settings)
    state = SessionState(
        session_id="s1",
        caller_identity="caller-1",
        mode=AgentMode.ASSISTED,
        ai_enabled=True,
    )
    agent = SupportAgent(state, sink=_FakeSink())

    with pytest.raises(agents.StopResponse):
        await agent.on_user_turn_completed(None, await _turn("so then I restarted it"))


@pytest.mark.asyncio
async def test_assisted_mode_replies_when_directly_addressed(monkeypatch):
    monkeypatch.setattr("agent.main.get_agent_settings", _settings)
    state = SessionState(
        session_id="s1",
        caller_identity="caller-1",
        mode=AgentMode.ASSISTED,
        ai_enabled=True,
    )
    sink = _FakeSink()
    agent = SupportAgent(state, sink=sink)

    # Should not raise StopResponse.
    await agent.on_user_turn_completed(None, await _turn("hey assistant, what was the order?"))
    assert sink.emitted == []


@pytest.mark.asyncio
async def test_ai_disabled_stops_response(monkeypatch):
    monkeypatch.setattr("agent.main.get_agent_settings", _settings)
    state = SessionState(
        session_id="s1",
        caller_identity="caller-1",
        mode=AgentMode.SOLO,
        ai_enabled=False,
    )
    agent = SupportAgent(state, sink=_FakeSink())

    with pytest.raises(agents.StopResponse):
        await agent.on_user_turn_completed(None, await _turn("hello"))


@pytest.mark.asyncio
async def test_solo_mode_replies_freely(monkeypatch):
    monkeypatch.setattr("agent.main.get_agent_settings", _settings)
    state = SessionState(
        session_id="s1",
        caller_identity="caller-1",
        mode=AgentMode.SOLO,
        ai_enabled=True,
    )
    sink = _FakeSink()
    agent = SupportAgent(state, sink=sink)

    await agent.on_user_turn_completed(None, await _turn("hello"))
    assert sink.emitted == []


@pytest.mark.asyncio
async def test_caller_turn_is_stored_once(monkeypatch):
    """The turn callback and the STT event both see each caller turn."""
    monkeypatch.setattr("agent.main.get_agent_settings", _settings)
    state = SessionState(session_id="s1", caller_identity="caller-1")
    sink = _FakeSink()
    session = rtc.EventEmitter()
    _wire_transcript_sources(session, state, sink)

    session.emit(
        "user_input_transcribed",
        UserInputTranscribedEvent(transcript="hello", is_final=True, language="en"),
    )
    await SupportAgent(state, sink=sink).on_user_turn_completed(None, await _turn("hello"))

    assert [(u["role"], u["source"], u["text"], u["language"]) for u in sink.emitted] == [
        ("caller", "agent_stt", "hello", "en")
    ]


def test_the_audio_of_the_caller_is_the_only_input():
    options = start_options("caller-1")
    # Each name is a real option of the installed library version.
    assert set(options) <= set(inspect.signature(AgentSession.start).parameters)
    assert options["record"] is False
    assert options["session_host"] is False
    room = options["room_options"]
    assert room.participant_identity == "caller-1"
    assert room.get_text_input_options() is None
    assert room.get_audio_input_options().pre_connect_audio is False
    assert room.get_video_input_options() is None
    assert room.get_audio_output_options() is not None
    assert room.close_on_disconnect is False
