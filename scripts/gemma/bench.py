"""Speed test of the Gemma server with the prompt of the support agent (#2634).

    agent/.venv/bin/python scripts/gemma/bench.py [--n 10] [--image a.jpg]

Reports, as median and slowest of N calls:
  first token      time to the first text
  first sentence   time to the end of the first sentence; speech can start then
  two-step         picture check first, then the answer (first sentence of it)
Synthetic text only. Run it alone and during a GPU run of the model team.
"""

import argparse
import asyncio
import base64
import json
import os
import re
import statistics
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parents[2] / "agent"))
from agent.gemma import make_client
from agent.prompts import compose_instructions
from agent.state import AgentMode

CHECK = (
    "Look at the picture. Is it clear enough and does it show enough to answer the caller's "
    "question? Reply ENOUGH, or name in ten words or fewer what is missing."
)
HISTORY = [
    ("user", "Hi, my washing machine does not start."),
    ("assistant", "I am sorry to hear that. What do you see on the display?"),
    ("user", "There is a red light next to a small key symbol, and it blinks."),
    ("assistant", "Thank you. Does the door click when you close it?"),
] * 4


def key() -> str:
    path = Path(os.environ.get("GEMMA_HOME", Path.home() / "rs-gemma")) / "api-key.env"
    return path.read_text().split("=", 1)[1].strip()


async def ask(client, messages, max_tokens=120):
    start = time.perf_counter()
    first = sentence = None
    text, count = "", 0
    stream = await client.chat.completions.create(
        model="gemma", messages=messages, stream=True, max_tokens=max_tokens, temperature=0.3,
        extra_body={"chat_template_kwargs": {"enable_thinking": False}},
    )
    async for chunk in stream:
        piece = chunk.choices[0].delta.content if chunk.choices else None
        if not piece:
            continue
        count += 1
        text += piece
        now = time.perf_counter() - start
        first = first or now
        if sentence is None and re.search(r"[.!?](\s|$)", text):
            sentence = now
    total = time.perf_counter() - start
    return {
        "first": first or total, "sentence": sentence or total, "total": total,
        "rate": count / max(total - (first or total), 1e-3), "text": text,
    }


def show(name, values):
    print(f"{name:34} median {statistics.median(values):.2f} s   slowest {max(values):.2f} s")


async def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--url", help="another server than the Gemma socket")
    ap.add_argument("--n", type=int, default=10)
    ap.add_argument("--image", help="a synthetic or public picture (JPEG)")
    ap.add_argument("--json", help="write the raw results to this file")
    args = ap.parse_args()
    client = make_client(
        base_url=args.url or "http://gemma/v1", api_key=key(), timeout=60,
        uds=None if args.url else os.environ.get("GEMMA_SOCK", str(Path.home() / "rs-gemma/run/llm.sock")),
    )

    system = {"role": "system", "content": compose_instructions(AgentMode.SOLO)}
    history = [{"role": r, "content": c} for r, c in HISTORY]
    raw = {}

    async def series(name, question, parallel=1, two_step=False):
        async def one(i):
            # A different question each time: only the shared start is cached,
            # as in a real call.
            text = f"{question} This is try number {i}."
            image = [{"type": "image_url", "image_url": {"url": picture}}] if picture else []
            user = {"role": "user", "content": [{"type": "text", "text": text}, *image]}
            check = 0.0
            if two_step:
                r = await ask(client, [{"role": "system", "content": CHECK}, user], max_tokens=24)
                check, note = r["total"], r["text"]
                user["content"].insert(0, {"type": "text", "text": f"[Picture check: {note}]"})
            r = await ask(client, [system, *history, user])
            r["sentence"] += check
            r["first"] += check
            r["check"] = check
            return r

        results = []
        for i in range(0, args.n, parallel):
            results += await asyncio.gather(*(one(i + j) for j in range(parallel)))
        raw[name] = results
        show(f"{name}: first token", [r["first"] for r in results])
        show(f"{name}: first sentence", [r["sentence"] for r in results])
        if two_step:
            show(f"{name}: picture check only", [r["check"] for r in results])
        print(f"{'':34} {statistics.median(r['rate'] for r in results):.0f} tokens/s"
              f"   e.g. {results[-1]['text'][:110]!r}")

    picture = None
    await ask(client, [system, {"role": "user", "content": "Hello"}])  # warm up
    await series("text", "What do I do now?")
    await series("text, 2 calls", "What do I do now?", parallel=2)
    if args.image:
        data = base64.b64encode(Path(args.image).read_bytes()).decode()
        picture = f"data:image/jpeg;base64,{data}"
        await series("picture", "Which button do I press?")
        await series("picture, two-step", "Which button do I press?", two_step=True)
    if args.json:
        Path(args.json).write_text(json.dumps(raw, indent=1))


asyncio.run(main())
