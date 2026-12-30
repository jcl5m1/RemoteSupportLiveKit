"""The warm-up request of a new job process (#2748)."""

from __future__ import annotations

import asyncio
import threading
import time

import pytest

from agent import main, warmup
from tests.test_gemma import _settings, _uds, server  # noqa: F401


async def _warm(monkeypatch, settings) -> float:
    monkeypatch.setattr(warmup, "get_agent_settings", lambda: settings)
    started = time.perf_counter()
    warmup.warm_up(None)
    returned = time.perf_counter() - started
    for _ in range(200):
        if not any(t.name == "warm-up" for t in threading.enumerate()):
            return returned
        await asyncio.sleep(0.05)
    raise AssertionError("the warm-up does not end")


def test_the_worker_uses_it() -> None:
    assert main.server.setup_fnc is warmup.warm_up


async def test_it_sends_one_plan_and_one_answer_request(server, monkeypatch) -> None:  # noqa: F811
    await _warm(monkeypatch, _uds(server))
    assert len(server.requests) == 2
    assert "Hello." in str(server.requests[-1]["messages"][-1]["content"])


@pytest.mark.parametrize("mode", ["hang", "error"])
async def test_a_process_does_not_wait_for_a_gemma_that_is_down(server, monkeypatch, mode) -> None:  # noqa: F811
    server.mode = mode
    assert await _warm(monkeypatch, _uds(server)) < 2  # the time to load the library only


async def test_a_wrong_setting_does_not_stop_the_process(monkeypatch) -> None:
    def broken():
        raise ValueError("no settings")

    await _warm(monkeypatch, _settings(llm_model="openai/gpt-5"))
    monkeypatch.setattr(warmup, "get_agent_settings", broken)
    warmup.warm_up(None)
