"""One request to Gemma when a job process starts, before it has a call (#2748).

Each call gets a new process. Without this, its first request loads the client library
and opens the first connection: the first answer came about 0.5 s later, and after a
container start the plan (agent/plan.py) was too late.

It runs in a thread, so a call never waits for it. A fault here has no effect: the call
finds out by itself if Gemma answers.
"""

from __future__ import annotations

import asyncio
import logging
import threading

from livekit.agents import JobProcess, llm

from . import models
from .config import get_agent_settings
from .prompts import compose_instructions
from .state import AgentMode
from .vision_input import NO_CAMERA_NOTE

logger = logging.getLogger("support-agent.warmup")

_LIMIT_S = 10.0


async def _ask(settings) -> None:
    guard = models.make_agent_llm(settings)
    ctx = llm.ChatContext.empty()
    # The real prompt: the server then has the start of each call in its cache.
    ctx.add_message(
        role="system", content=compose_instructions(AgentMode.SOLO) + NO_CAMERA_NOTE
    )
    ctx.add_message(role="user", content="Hello.")
    try:
        async with guard.chat(chat_ctx=ctx) as stream:
            async for _ in stream:
                break
        logger.info("warm-up done, gemma answers: %s", guard.available)
    finally:
        await guard.aclose()


def _run(settings) -> None:
    try:
        asyncio.run(asyncio.wait_for(_ask(settings), timeout=_LIMIT_S))
    except Exception as exc:  # noqa: BLE001
        logger.warning("no warm-up: %s", type(exc).__name__)


def warm_up(_proc: JobProcess) -> None:
    """``setup_fnc`` of the worker."""
    try:
        from livekit.plugins import openai  # noqa: F401  (only possible in the main thread)

        settings = get_agent_settings()
    except Exception as exc:  # noqa: BLE001
        logger.warning("no warm-up: %s", type(exc).__name__)
        return
    threading.Thread(target=_run, args=(settings,), name="warm-up", daemon=True).start()
