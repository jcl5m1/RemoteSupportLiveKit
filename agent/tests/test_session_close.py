"""The end of the call with words of the caller that arrive late (#2760).

The agent waits for the last words before the session closes. When they arrive,
livekit-agents prepares an answer. Nobody hears it, so the session must not wait
for it.
"""

from __future__ import annotations

import asyncio
from dataclasses import replace

import pytest
from livekit.agents.voice.audio_recognition import _PreemptiveGenerationInfo

from tests.test_vision_early import _Call, _end_of_turn

LAST = "And my screen is black."


class _LastWords:
    """The part of FeedbackFlow that waits for the last words of the caller."""

    def __init__(self, call: _Call, *, turn_ends: bool, error: Exception | None = None) -> None:
        self._call, self._turn_ends, self._error = call, turn_ends, error

    def claims(self, text: str) -> bool:
        return False

    def on_turn(self, text: str) -> bool:
        return False

    async def before_close(self) -> None:
        activity = self._call.session._activity
        await asyncio.sleep(0.05)
        activity.on_preemptive_generation(
            _PreemptiveGenerationInfo(
                new_transcript=LAST, transcript_confidence=1.0, started_speaking_at=None
            )
        )
        if self._turn_ends:
            activity.on_end_of_turn(replace(_end_of_turn(LAST), skip_reply=True))
        await asyncio.sleep(0.05)
        if self._error is not None:
            raise self._error


@pytest.mark.parametrize("error", [None, RuntimeError("no transcript")])
@pytest.mark.parametrize("turn_ends", [True, False])
async def test_the_session_closes_when_the_last_words_come_late(turn_ends, error) -> None:
    async with _Call() as call:
        items: list[tuple[str, str]] = []
        call.session.on(
            "conversation_item_added",
            lambda ev: items.append((ev.item.role, ev.item.text_content)),
        )
        call.agent.feedback = _LastWords(call, turn_ends=turn_ends, error=error)
        await asyncio.wait_for(call.session.aclose(), timeout=3)
        # The words stay in the transcript, the answer that nobody heard does not.
        assert items == ([("user", LAST)] if turn_ends else [])
