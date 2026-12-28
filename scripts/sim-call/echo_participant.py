#!/usr/bin/env python3
"""Dummy agent participant for local tests of mode chat (#2417).

It joins an open-meeting room of the LOCAL sim stack with a data-only token
(the grants of scripts/vision-runner: no publish, subscribe and data only).
It watches the tester's camera. It answers each chat message of the tester
with a directed chat reply that names the main colour of the newest frame.
It uses no model. Run it with the agent venv of the stack:

    ~/rs-sim/stack/envs/agent/bin/python scripts/sim-call/echo_participant.py \
        --call sim-1234 --max-seconds 300
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import secrets
import time
from datetime import timedelta
from pathlib import Path

CHAT_TOPIC = "chat"


def read_secrets(path: Path) -> dict[str, str]:
    out = {}
    for line in path.read_text().splitlines():
        if "=" in line and not line.startswith("#"):
            k, v = line.split("=", 1)
            out[k.strip()] = v.strip()
    return out


def colour_name(r: float, g: float, b: float) -> str:
    if max(r, g, b) - min(r, g, b) < 30:
        return "grey or white"
    return {0: "red", 1: "green", 2: "blue"}[max(range(3), key=lambda i: (r, g, b)[i])]


def describe(frame) -> str:
    """Main colour of the non-white pixels of an RGBA frame."""
    import numpy as np
    from livekit import rtc

    rgba = frame.convert(rtc.VideoBufferType.RGBA)
    a = np.frombuffer(bytes(rgba.data), np.uint8).reshape(rgba.height, rgba.width, 4)[..., :3]
    a = a.astype(np.int16)
    mask = (a.max(axis=2) - a.min(axis=2)) > 60  # coloured pixels only
    if not mask.any():
        return f"{rgba.width}x{rgba.height} frame, no strong colour"
    r, g, b = (float(a[..., i][mask].mean()) for i in range(3))
    share = 100.0 * mask.mean()
    return f"{rgba.width}x{rgba.height} frame, mostly {colour_name(r, g, b)} ({share:.0f}% coloured)"


async def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--call", required=True, help="meeting code; the room is call_<code>")
    ap.add_argument("--url", default="ws://127.0.0.1:7890")
    ap.add_argument("--secrets", type=Path,
                    default=Path(os.environ.get("SIM_STACK", Path.home() / "rs-sim/stack"))
                    / "secrets.env")
    ap.add_argument("--max-seconds", type=float, default=300)
    args = ap.parse_args()
    if not args.url.startswith(("ws://127.0.0.1:", "ws://localhost:")):
        raise SystemExit("echo participant: local stack only (ws://127.0.0.1:<port>)")

    from livekit import api, rtc

    s = read_secrets(args.secrets)
    room_name = f"call_{args.call}"
    identity = f"agent-echo-{secrets.token_hex(4)}"
    token = (
        api.AccessToken(s["LIVEKIT_API_KEY"], s["LIVEKIT_API_SECRET"])
        .with_identity(identity)
        .with_name("Echo demo")
        .with_ttl(timedelta(seconds=args.max_seconds + 60))
        .with_grants(api.VideoGrants(room_join=True, room=room_name, can_subscribe=True,
                                     can_publish=False, can_publish_data=True))
        .to_jwt()
    )
    room = rtc.Room()
    latest: dict = {}
    tasks: set[asyncio.Task] = set()

    async def read_video(track) -> None:
        async for ev in rtc.VideoStream(track):
            latest["frame"] = ev.frame

    @room.on("track_subscribed")
    def _on_track(track, _pub, participant) -> None:
        if track.kind == rtc.TrackKind.KIND_VIDEO:
            t = asyncio.create_task(read_video(track))
            tasks.add(t)

    @room.on("data_received")
    def _on_data(packet) -> None:
        if packet.topic != CHAT_TOPIC or packet.participant is None:
            return
        try:
            question = json.loads(packet.data).get("text", "")
        except ValueError:
            return
        sender = packet.participant.identity

        async def reply() -> None:
            await asyncio.sleep(1.0)  # let a few new frames arrive
            frame = latest.get("frame")
            seen = describe(frame) if frame is not None else "no camera frame"
            text = f"echo: {question!r}; I see a {seen}"
            await room.local_participant.publish_data(
                json.dumps({"text": text, "ts": int(time.time() * 1000)}),
                reliable=True, topic=CHAT_TOPIC, destination_identities=[sender])
            print(f"replied to {sender}: {text}", flush=True)

        t = asyncio.create_task(reply())
        tasks.add(t)

    await room.connect(args.url, token)
    print(f"echo participant {identity} in {room_name}", flush=True)
    try:
        await asyncio.sleep(args.max_seconds)
    finally:
        await room.disconnect()


if __name__ == "__main__":
    asyncio.run(main())
