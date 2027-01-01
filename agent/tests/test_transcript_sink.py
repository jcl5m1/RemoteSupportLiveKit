"""TranscriptSink batching: items emitted during an in-flight POST still flush."""

from __future__ import annotations

import asyncio
import enum
import json
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import httpx

from agent import state as state_module
from agent import transcript_sink
from agent.state import SessionState
from agent.transcript_sink import TranscriptSink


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
    started_at = datetime.now(UTC)

    def __init__(self, http) -> None:
        self._http = http

    def offset_ms(self, at: datetime) -> int:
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


class _Backend:
    """The caller joins after the agent loaded the session, as in production."""

    def __init__(self, started_at: str | None, *, known_after: int = 0) -> None:
        self.started_at = started_at
        self.known_after = known_after  # number of session reads without a start
        self.reads = 0
        self.rows: list[dict] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/utterances"):
            self.rows += json.loads(request.content)["utterances"]
            return httpx.Response(200, json={})
        if request.url.path.endswith("/transcript"):
            return httpx.Response(200, json={"utterances": []})
        self.reads += 1
        started = self.started_at if self.reads > self.known_after else None
        return httpx.Response(200, json={"caller_identity": "caller-1", "started_at": started})


async def _load(backend, monkeypatch) -> SessionState:
    real = httpx.AsyncClient
    monkeypatch.setattr(
        httpx, "AsyncClient", lambda **kw: real(transport=httpx.MockTransport(backend), **kw)
    )
    monkeypatch.setattr(transcript_sink, "BATCH_INTERVAL_SECONDS", 0.05)
    monkeypatch.setattr(state_module, "START_POLL_SECONDS", 0.05)
    settings = SimpleNamespace(backend_url="http://backend", service_api_key="k")
    return await SessionState.load("sess-1", settings)


async def test_times_are_right_when_the_caller_joins_after_the_load(monkeypatch) -> None:
    started = datetime.now(UTC) - timedelta(seconds=30)
    backend = _Backend(started.isoformat(), known_after=3)
    state = await _load(backend, monkeypatch)
    assert state.started_at is None
    state.watch_start()
    sink = TranscriptSink(state=state, settings=None)
    sink.emit(role="agent", identity="agent", source="agent_llm", text="hello")
    await asyncio.sleep(0.1)
    sink.emit(role="caller", identity="caller-1", source="agent_stt", text="hi")
    await asyncio.sleep(0.4)
    await sink.flush_and_close()
    first, second = (r["start_ms"] for r in backend.rows)
    assert 30_000 <= first < 30_400
    assert 100 <= second - first < 300
    assert state.now_offset_ms() > second
    reads = backend.reads
    await asyncio.sleep(0.15)
    assert backend.reads == reads  # known: no more questions


async def test_transcript_does_not_wait_forever_for_the_start(monkeypatch) -> None:
    backend = _Backend(None)
    state = await _load(backend, monkeypatch)
    monkeypatch.setattr(transcript_sink, "START_WAIT_SECONDS", 0.2)
    state.watch_start()
    sink = TranscriptSink(state=state, settings=None)
    await asyncio.sleep(0.1)
    sink.emit(role="agent", identity="agent", source="agent_llm", text="hello")
    await asyncio.sleep(0.1)
    assert backend.rows == []
    await asyncio.sleep(0.4)
    (row,) = backend.rows
    assert 100 <= row["start_ms"] < 400  # from the load of the session
    await state.stop_watch()


async def test_short_call_is_saved_at_the_end(monkeypatch) -> None:
    backend = _Backend(None)
    state = await _load(backend, monkeypatch)
    sink = TranscriptSink(state=state, settings=None)
    sink.emit(role="agent", identity="agent", source="agent_llm", text="hello")
    await sink.flush_and_close()
    assert [r["text"] for r in backend.rows] == ["hello"]


async def test_a_large_rest_goes_out_in_parts_of_200() -> None:
    """After a long outage of the backend. It refuses more than 200 in one request (#2909)."""
    http = _HeldClient()
    http.release_first.set()
    sink = TranscriptSink(state=_State(http), settings=None)
    sink._flush_task = asyncio.create_task(asyncio.sleep(0))
    sink._buffer = [{"client_utterance_id": str(i), "text": str(i)} for i in range(450)]
    await sink.flush_and_close()
    assert [len(batch) for batch in http.posted] == [200, 200, 50]
    assert [u["text"] for batch in http.posted for u in batch] == [str(i) for i in range(450)]
