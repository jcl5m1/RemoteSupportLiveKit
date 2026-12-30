"""Load test: N calls at the same time, with the agent's own request path (#2634).

    agent/.venv/bin/python scripts/gemma/load.py --calls 1,2,3,4,6,8

Each call has several caller turns (no camera), with the hidden plan, the rules,
the filter and the time limits of production. No speech, no LiveKit. The turns of
all calls start together: that is harder than real calls, where callers speak at
different times. Prints for each number of calls the delay to the first sentence,
the plans that came too late, and the replies that were the outage message.
"""

import argparse
import asyncio
import logging
import os
import re
import sys
import time
from pathlib import Path

ROOT = Path(__file__).parents[2]
sys.path[:0] = [str(ROOT / "agent")]
from agent.config import AgentSettings
from agent.prompts import compose_instructions
from agent.state import AgentMode
from livekit.agents import llm

from agent import models, vision_input

TURNS = [
    "My washing machine does not start.",
    "It blinks red. The door is closed.",
    "There is a loose wire at the plug. Can I push it back in?",
    "How do I boil potatoes?",
    "What do you see in front of me?",
    "I burned my hand on the pan.",
]


class LatePlans(logging.Handler):
    count = 0

    def emit(self, record):
        LatePlans.count += "no plan for this answer" in record.getMessage()


async def one_call(settings, barrier, results):
    down = []
    guard = models.make_agent_llm(settings, on_down=down.append)
    ctx = llm.ChatContext.empty()
    ctx.add_message(role="system", content=compose_instructions(AgentMode.SOLO) + vision_input.NO_CAMERA_NOTE)
    for said in TURNS:
        await barrier.wait()
        ctx.add_message(role="user", content=said)
        start, first, text = time.perf_counter(), None, ""
        async with guard.chat(chat_ctx=ctx) as stream:
            async for chunk in stream:
                if chunk.delta and chunk.delta.content:
                    text += chunk.delta.content
                    if first is None and re.search(r"[.!?](\s|$)", text):
                        first = time.perf_counter() - start
        end = time.perf_counter() - start
        results.append((first or end, end, "not available" in text or "lost the connection" in text))
        ctx.add_message(role="assistant", content=text)
    await guard.aclose()


async def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--calls", default="1,2,3,4,6,8")
    ap.add_argument("--rounds", type=int, default=2)
    args = ap.parse_args()
    key = (Path.home() / "rs-gemma/api-key.env").read_text().split("=", 1)[1].strip()
    settings = AgentSettings(
        _env_file=None, livekit_url="ws://x", livekit_api_key="x", livekit_api_secret="x",
        service_api_key="x", llm_model="local:gemma", local_llm_url="http://gemma/v1",
        local_llm_uds=os.environ.get("GEMMA_SOCK", str(Path.home() / "rs-gemma/run/llm.sock")),
        local_llm_api_key=key,
    )
    log = logging.getLogger("support-agent.gemma")
    log.addHandler(LatePlans())
    log.propagate = False
    print("calls  first sentence: median / 95% / slowest   full reply: median   late plans   outage messages")
    for n in (int(x) for x in args.calls.split(",")):
        results, LatePlans.count = [], 0
        for _ in range(args.rounds):
            barrier = asyncio.Barrier(n)
            await asyncio.gather(*(one_call(settings, barrier, results) for _ in range(n)))
        first, full = sorted(r[0] for r in results), sorted(r[1] for r in results)
        k = len(results)
        print(f"{n:5}  {first[k // 2]:.2f} / {first[int(k * 0.95)]:.2f} / {first[-1]:.2f} s {'':18}"
              f"{full[k // 2]:.2f} s {'':10}{LatePlans.count}/{k} {'':7}{sum(r[2] for r in results)}/{k}", flush=True)


asyncio.run(main())
