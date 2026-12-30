"""The AI switch reaches the agent at once, not with the heartbeat (#2666)."""

from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace

import httpx
import pytest
from livekit import rtc

from agent.control import CONTROL_TOPIC, ControlPlane
from agent.state import AgentMode, SessionState


class _Audio(SimpleNamespace):
    def set_audio_enabled(self, on: bool) -> None:
        self.on = on

    def set_transcription_enabled(self, on: bool) -> None:
        pass


class _Agent:
    async def update_instructions(self, text: str) -> None:
        pass


def _control(remote: dict | None = None):
    def backend(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=remote or {})

    state = SessionState(
        session_id="s1", caller_identity="caller-1", metadata_version=4,
        _http=httpx.AsyncClient(transport=httpx.MockTransport(backend), base_url="http://b"),
    )
    session = SimpleNamespace(output=_Audio(on=True), input=_Audio(on=True), interrupt=lambda: None)
    control = ControlPlane(
        session=session, agent=_Agent(), state=state, settings=SimpleNamespace(heartbeat_seconds=30)
    )
    room = rtc.EventEmitter()
    control.attach(room)
    return control, room, state


def _metadata(v: int, ai: bool, mode: str = "SOLO") -> str:
    return json.dumps({"v": v, "ai_enabled": ai, "mode": mode})


async def test_the_new_metadata_counts():
    _, room, state = _control()
    # As livekit.rtc.Room emits it: the old value, then the new one.
    room.emit("room_metadata_changed", _metadata(4, True), _metadata(5, False))
    await asyncio.sleep(0)
    assert state.ai_enabled is False and state.metadata_version == 5
    room.emit("room_metadata_changed", _metadata(5, False), _metadata(3, True))  # out of order
    room.emit("room_metadata_changed", "", "not json")
    await asyncio.sleep(0)
    assert state.ai_enabled is False


async def test_metadata_does_not_change_the_mode():
    """It can be older than what the agent sees in the room."""
    _, room, state = _control()
    state.mode = AgentMode.ASSISTED
    room.emit("room_metadata_changed", "", _metadata(5, True, "SOLO"))
    await asyncio.sleep(0.01)
    assert state.mode is AgentMode.ASSISTED


async def test_the_heartbeat_still_brings_a_forced_mode():
    control, room, state = _control(
        {"metadata_version": 5, "agent_mode": "WRAP_UP", "ai_enabled": True}
    )
    room.emit("room_metadata_changed", "", _metadata(5, True, "WRAP_UP"))
    await control._reconcile()
    assert state.mode is AgentMode.WRAP_UP


@pytest.mark.parametrize("name", ["ai_enabled", "enabled"])
async def test_the_message_of_the_app(name):
    _, room, state = _control()
    packet = SimpleNamespace(
        topic=CONTROL_TOPIC, data=json.dumps({name: False}).encode(),
        participant=SimpleNamespace(identity="support-abc"),
    )
    room.emit("data_received", packet)
    await asyncio.sleep(0)
    assert state.ai_enabled is False


async def test_the_server_is_right_after_a_message_it_refused():
    """Review 8: the version is the same, but the switch is not."""
    control, room, state = _control(
        {"metadata_version": 4, "agent_mode": "SOLO", "ai_enabled": True}
    )
    packet = SimpleNamespace(
        topic=CONTROL_TOPIC, data=b'{"ai_enabled": false}',
        participant=SimpleNamespace(identity="support-abc"),
    )
    room.emit("data_received", packet)
    await asyncio.sleep(0)
    assert state.ai_enabled is False
    await control._reconcile()
    assert state.ai_enabled is True


@pytest.mark.parametrize("raw", [b"[]", b"1", b"null"])
async def test_a_message_that_is_no_object(raw):
    _, room, state = _control()
    room.emit("data_received", SimpleNamespace(
        topic=CONTROL_TOPIC, data=raw, participant=SimpleNamespace(identity="support-abc")
    ))
    assert state.ai_enabled is True
