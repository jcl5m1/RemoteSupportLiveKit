"""Failure reports of the worker (#2616)."""

from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace

import httpx
import pytest

from agent.failures import AnswerWatch, FailureReporter, error_code, wire_failure_sources


class _Reports:
    def __init__(self) -> None:
        self.items: list[tuple[str, dict]] = []

    def report(self, failure_type: str, **detail) -> None:
        self.items.append((failure_type, detail))

    def error(self, component: str, exc: BaseException) -> None:
        self.report("agent_error", component=component, code=error_code(exc))

    def on_close(self, callback) -> None:
        self.close = callback

    @property
    def types(self) -> list[str]:
        return [t for t, _ in self.items]


def _watch(reports, **kw) -> AnswerWatch:
    return AnswerWatch(reports, slow_seconds=0.05, no_answer_seconds=0.15, **kw)


@pytest.mark.asyncio
async def test_fast_answer_is_not_a_failure():
    r = _Reports()
    w = _watch(r)
    w.expect_answer()
    w.agent_speaks()
    await asyncio.sleep(0.2)
    w.caller_gone()
    assert r.items == []


@pytest.mark.asyncio
async def test_slow_and_no_answer():
    r = _Reports()
    w = _watch(r)
    w.expect_answer()
    await asyncio.sleep(0.08)
    w.agent_speaks()
    assert r.types == ["agent_slow_answer"]
    assert r.items[0][1]["elapsed_ms"] >= 50
    w.expect_answer()
    await asyncio.sleep(0.2)
    w.agent_speaks()  # too late: already reported, no second row
    assert r.types == ["agent_slow_answer", "agent_no_answer"]


@pytest.mark.asyncio
async def test_wait_starts_when_the_caller_stops_speaking():
    r = _Reports()
    w = _watch(r)
    w.caller_state(True)
    w.caller_state(False)
    await asyncio.sleep(0.06)  # end-of-turn delay counts
    w.expect_answer()
    w.agent_speaks()
    assert r.types == ["agent_slow_answer"]


@pytest.mark.asyncio
async def test_long_caller_speech_is_not_a_wait():
    r = _Reports()
    w = _watch(r)
    w.expect_answer()
    w.caller_state(True)
    await asyncio.sleep(0.2)
    w.caller_state(False)
    w.agent_speaks()
    assert r.items == []


@pytest.mark.asyncio
async def test_silence_is_correct_when_the_agent_may_not_speak():
    r = _Reports()
    w = _watch(r, may_speak=lambda: False)
    w.expect_answer()
    await asyncio.sleep(0.2)
    assert r.items == []


@pytest.mark.asyncio
async def test_caller_leaves_after_a_long_wait():
    r = _Reports()
    w = _watch(r)
    w.expect_answer()
    w.caller_gone()
    assert r.items == []
    w.expect_answer()
    await asyncio.sleep(0.08)
    w.caller_gone()
    assert r.types == ["agent_no_answer"]


class _Emitter:
    def __init__(self) -> None:
        self.handlers: dict = {}

    def on(self, name):
        def add(fn):
            self.handlers[name] = fn
            return fn

        return add


@pytest.mark.asyncio
async def test_session_events():
    r, session, room = _Reports(), _Emitter(), _Emitter()
    wire_failure_sources(session, room, "caller-1", r, _watch(r))
    status = type("APIStatusError", (Exception,), {"status_code": 429})("private words")
    on_error = session.handlers["error"]
    on_error(SimpleNamespace(
        error=SimpleNamespace(type="llm_error", recoverable=True, error=status)))
    assert r.items == []
    on_error(SimpleNamespace(
        error=SimpleNamespace(type="llm_error", recoverable=False, error=status)))
    on_error(SimpleNamespace(error=ValueError("private words")))
    session.handlers["close"](SimpleNamespace(reason="job_shutdown"))
    session.handlers["close"](SimpleNamespace(reason="error"))
    assert r.items == [
        ("agent_error", {"component": "llm", "code": "APIStatusError:429"}),
        ("agent_error", {"component": "session", "code": "ValueError"}),
        ("agent_error", {"component": "session", "code": "closed_by_error"}),
    ]


def _reporter(handler) -> FailureReporter:
    client = httpx.AsyncClient(transport=httpx.MockTransport(handler), base_url="http://b")
    return FailureReporter("s1", None, client=client, retry_seconds=0.0)


@pytest.mark.asyncio
async def test_reporter_retries_with_the_same_id_and_no_text():
    bodies = []

    def handler(request):
        bodies.append(json.loads(request.content))
        return httpx.Response(503 if len(bodies) == 1 else 200, json={"accepted": 1})

    rep = _reporter(handler)
    rep.error("llm", RuntimeError("private words"))
    await rep.aclose()
    assert len(bodies) == 2
    assert bodies[0] == bodies[1]
    assert "private" not in json.dumps(bodies)
    [failure] = bodies[0]["failures"]
    assert failure["detail"] == {"component": "llm", "code": "RuntimeError"}


@pytest.mark.asyncio
async def test_reporter_never_raises():
    def handler(request):
        raise httpx.ConnectError("down")

    rep = _reporter(handler)
    rep.on_close(lambda: rep.report("agent_no_answer", elapsed_ms=1))
    rep.report("agent_slow_answer", elapsed_ms=1)
    await rep.aclose()
