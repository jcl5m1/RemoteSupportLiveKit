"""Opt-in caller camera frames for the LLM (agent/vision_input.py)."""

from __future__ import annotations

import os

import pytest
from livekit import rtc
from livekit.agents import llm

os.environ.setdefault("LIVEKIT_URL", "wss://fake")
os.environ.setdefault("LIVEKIT_API_KEY", "key")
os.environ.setdefault("LIVEKIT_API_SECRET", "secret")
os.environ.setdefault("SERVICE_API_KEY", "svc")

from agent.main import SupportAgent
from agent.state import AgentMode, SessionState
from agent.vision_input import MAX_SIDE, CallerCamera


class _Sink:
    def emit(self, **kwargs) -> None:
        pass


def _frame() -> rtc.VideoFrame:
    return rtc.VideoFrame(4, 2, rtc.VideoBufferType.RGBA, bytes(4 * 2 * 4))


def _state() -> SessionState:
    return SessionState(
        session_id="s1", caller_identity="caller-1", mode=AgentMode.SOLO, ai_enabled=True
    )


def test_add_to_without_frame_leaves_message() -> None:
    msg = llm.ChatMessage(role="user", content=["what is this?"])
    assert CallerCamera("caller-1").add_to(msg) is False
    assert msg.content == ["what is this?"]


def test_add_to_appends_newest_frame() -> None:
    camera = CallerCamera("caller-1")
    camera.latest = _frame()
    msg = llm.ChatMessage(role="user", content=["what is this?"])
    assert camera.add_to(msg) is True
    image = msg.content[-1]
    assert isinstance(image, llm.ImageContent)
    assert image.image is camera.latest
    assert image.inference_width == MAX_SIDE


@pytest.mark.asyncio
async def test_agent_adds_frame_to_caller_turn(monkeypatch) -> None:
    class _S:
        wake_phrases = ("hey agent",)

    monkeypatch.setattr("agent.main.get_agent_settings", lambda: _S())
    camera = CallerCamera("caller-1")
    camera.latest = _frame()
    agent = SupportAgent(_state(), sink=_Sink(), camera=camera)
    msg = llm.ChatMessage(role="user", content=["what colour is this?"])
    await agent.on_user_turn_completed(None, msg)
    assert any(isinstance(c, llm.ImageContent) for c in msg.content)


def test_camera_note_only_with_vision() -> None:
    from agent.vision_input import VISION_NOTE

    assert VISION_NOTE in SupportAgent(_state(), sink=_Sink(), camera=CallerCamera("c")).instructions
    assert VISION_NOTE not in SupportAgent(_state(), sink=_Sink()).instructions


@pytest.mark.asyncio
async def test_agent_without_camera_sends_text_only(monkeypatch) -> None:
    class _S:
        wake_phrases = ("hey agent",)

    monkeypatch.setattr("agent.main.get_agent_settings", lambda: _S())
    agent = SupportAgent(_state(), sink=_Sink())
    msg = llm.ChatMessage(role="user", content=["hello"])
    await agent.on_user_turn_completed(None, msg)
    assert msg.content == ["hello"]

