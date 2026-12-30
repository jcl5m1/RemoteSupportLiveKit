"""TranscriptSink batching: items emitted during an in-flight POST still flush."""

from __future__ import annotations

import asyncio
import enum

import httpx
from agent.transcript_sink import TranscriptSink

from agent import transcript_sink


class _Mode(enum.Enum):
    SOLO = "solo"


class _HeldClient:
    """Fake HTTP client. The first POST waits until the test releases it."""

    def __init__(self) -> None:
        self.release_first = asyncio.Event()
        self.first_started = asyncio.Event()
        self.posted: list[list[dict]] = []
        self.second_posted = asyncio.Event()

    async def post(self, url: str, json: dict, timeout: float) -> httpx.Response:
        if not self.posted and not self.first_started.is_set():
            self.first_started.set()
            await self.release_first.wait()
        self.posted.append(json["utterances"])
        if len(self.posted) >= 2:
            self.second_posted.set()
        return httpx.Response(200, request=httpx.Request("POST", "http://test" + url))


class _State:
    session_id = "sess-1"
    mode = _Mode.SOLO
    ai_enabled = True

    def __init__(self, http) -> None:
        self._http = http

    def now_offset_ms(self) -> int:
        return 0


async def test_item_emitted_during_post_is_flushed_by_timer() -> None:
    client = _HeldClient()
    sink = TranscriptSink(state=_State(client), settings=None)

    sink.emit(role="caller", identity="c", source="stt", text="first")
    await asyncio.wait_for(client.first_started.wait(), timeout=5)

    # The first flush is mid-POST: this item is buffered behind it.
    sink.emit(role="caller", identity="c", source="stt", text="second")
    client.release_first.set()

    # No further emits: a new timer must post the second item.
    timeout = transcript_sink.BATCH_INTERVAL_SECONDS + 1.5
    await asyncio.wait_for(client.second_posted.wait(), timeout=timeout)

    assert [u["text"] for u in client.posted[0]] == ["first"]
    assert [u["text"] for u in client.posted[1]] == ["second"]
    assert sink._buffer == []
    await sink.flush_and_close()
    assert len(client.posted) == 2
