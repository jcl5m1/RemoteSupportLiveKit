#!/usr/bin/env python3
"""Dummy agent participant for local tests of mode chat (#2417).

It joins an open-meeting room of the LOCAL sim stack with a data-only token
(the grants of scripts/vision-runner: no publish, subscribe and data only).
It watches the tester's camera. It answers each chat message of the tester
with a directed chat reply that names the main colour of the newest frame.
It uses no model. Run it with the agent venv of the stack:

    ~/rs-sim/stack/envs/agent/bin/python scripts/sim-call/echo_participant.py \
        --call sim-1234 --max-seconds 300

With --run-env FILE it is a stand-in for an external agent (mode external,
#2430): it waits for run.env and joins with LIVEKIT_TOKEN of the file. If
the token cannot publish (--agent-io chat), it answers each chat message of
the tester in chat only and checks that a microphone track is refused. If
the token can publish (--agent-io voice), it answers each caller turn with a
short tone on its microphone track and a chat reply. It also tries a camera
track and an attribute change, which the token must refuse. It never prints
the token.

    ~/rs-sim/stack/envs/agent/bin/python scripts/sim-call/echo_participant.py \
        --run-env ~/rs-sim/arnab-run/run.env --max-seconds 300
"""

from __future__ import annotations

import argparse
import asyncio
import base64
import contextlib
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
    ap.add_argument("--call", help="meeting code; the room is call_<code>")
    ap.add_argument("--run-env", type=Path,
                    help="external-agent stand-in: wait for this run.env and use its token")
    ap.add_argument("--url", default="ws://127.0.0.1:7890")
    ap.add_argument("--secrets", type=Path,
                    default=Path(os.environ.get("SIM_STACK", Path.home() / "rs-sim/stack"))
                    / "secrets.env")
    ap.add_argument("--max-seconds", type=float, default=300)
    args = ap.parse_args()
    if bool(args.call) == bool(args.run_env):
        raise SystemExit("echo participant: give exactly one of --call or --run-env")
    if args.run_env:
        await run_external(args)
        return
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


def token_video_grants(token: str) -> dict:
    """The video grants of a JWT (payload only, no signature check)."""
    payload = token.split(".")[1]
    return json.loads(base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4))).get("video", {})


async def refused(what: str, coro) -> None:
    """Report whether the server refused an action (it does not confirm a
    refused publish, so a timeout counts as refused)."""
    try:
        await asyncio.wait_for(coro, 10)
        print(f"stand-in: {what}: ALLOWED (unexpected)", flush=True)
    except Exception as exc:  # noqa: BLE001 - we only report the refusal
        print(f"stand-in: {what}: refused ({type(exc).__name__})", flush=True)


async def run_external(args) -> None:
    """Stand-in for the external agent: join with the token of run.env.
    A token that can publish (--agent-io voice): answer each caller turn with
    a tone on the microphone and a chat reply. A token that cannot publish
    (--agent-io chat): answer each chat message of the tester in chat only."""
    import numpy as np
    from livekit import rtc

    sr = 48000
    deadline = time.monotonic() + args.max_seconds
    while not args.run_env.exists():
        if time.monotonic() > deadline:
            raise SystemExit(f"no {args.run_env} in {args.max_seconds:.0f} s")
        await asyncio.sleep(0.5)
    env = read_secrets(args.run_env)  # KEY=VALUE lines
    print(f"stand-in: read {args.run_env}: keys {sorted(env)}", flush=True)
    if not env["LIVEKIT_URL"].startswith("ws://127.0.0.1:"):
        raise SystemExit("stand-in: local stack only")
    voice_io = token_video_grants(env["LIVEKIT_TOKEN"]).get("canPublish") is True
    print(f"stand-in: the token {'can' if voice_io else 'cannot'} publish media: "
          f"answers in {'voice and chat' if voice_io else 'chat only'}", flush=True)
    room = rtc.Room()
    tester = env["RS_TESTER_IDENTITY"]
    voice = {"last": None, "since": None, "answered": True}
    latest: dict = {}
    tasks: set[asyncio.Task] = set()

    async def read_audio(track) -> None:
        async for ev in rtc.AudioStream(track, sample_rate=sr, num_channels=1):
            a = np.frombuffer(bytes(ev.frame.data), np.int16).astype(np.float32)
            if a.size and float(np.sqrt(np.mean(a * a))) > 300:
                now = time.monotonic()
                if voice["since"] is None:
                    voice["since"] = now
                voice["last"] = now
                voice["answered"] = False

    async def read_video(track) -> None:
        async for ev in rtc.VideoStream(track):
            latest["frame"] = ev.frame

    async def say(text: str) -> None:
        await room.local_participant.publish_data(
            json.dumps({"text": text, "ts": int(time.time() * 1000)}),
            reliable=True, topic=CHAT_TOPIC, destination_identities=[tester])
        print(f"stand-in: replied: {text}", flush=True)

    @room.on("track_subscribed")
    def _on_track(track, _pub, participant) -> None:
        if participant.identity != tester:
            return
        if track.kind == rtc.TrackKind.KIND_AUDIO:
            tasks.add(asyncio.create_task(read_audio(track)))
        elif track.kind == rtc.TrackKind.KIND_VIDEO:
            tasks.add(asyncio.create_task(read_video(track)))

    @room.on("data_received")
    def _on_data(packet) -> None:
        if voice_io or packet.topic != CHAT_TOPIC or packet.participant is None:
            return
        if packet.participant.identity != tester:
            return
        try:
            question = json.loads(packet.data).get("text", "")
        except ValueError:
            return

        async def reply() -> None:
            await asyncio.sleep(1.0)  # let a few new frames arrive
            frame = latest.get("frame")
            seen = describe(frame) if frame is not None else "no camera frame"
            await say(f"stand-in: {question!r}; I see a {seen}")

        tasks.add(asyncio.create_task(reply()))

    await room.connect(env["LIVEKIT_URL"], env["LIVEKIT_TOKEN"])
    print(f"stand-in: {env['RS_PARTICIPANT_IDENTITY']} in {env['RS_ROOM']} "
          f"(tester {tester}, session {env['RS_SESSION_ID']})", flush=True)
    source = rtc.AudioSource(sr, 1)
    mic = rtc.LocalAudioTrack.create_audio_track("agent-voice", source)
    mic_options = rtc.TrackPublishOptions(source=rtc.TrackSource.SOURCE_MICROPHONE)
    if voice_io:
        await room.local_participant.publish_track(mic, mic_options)
        print("stand-in: microphone track published (allowed)", flush=True)
    else:
        await refused("microphone track", room.local_participant.publish_track(mic, mic_options))
    # The token must refuse these. The server drops a refused attribute change.
    await refused("camera track", room.local_participant.publish_track(
        rtc.LocalVideoTrack.create_video_track("cam", rtc.VideoSource(64, 64)),
        rtc.TrackPublishOptions(source=rtc.TrackSource.SOURCE_CAMERA)))
    with contextlib.suppress(Exception):
        await asyncio.wait_for(room.local_participant.set_attributes({"x": "1"}), 5)
    await asyncio.sleep(2)
    applied = room.local_participant.attributes.get("x") == "1"
    print(f"stand-in: attribute change: {'ALLOWED (unexpected)' if applied else 'refused'}",
          flush=True)
    n = sr // 100
    silence = np.zeros(n, np.int16)
    tone = (8000 * np.sin(2 * np.pi * 440 * np.arange(int(1.5 * sr)) / sr)).astype(np.int16)
    seen_tester = False
    try:
        while time.monotonic() < deadline:
            present = tester in room.remote_participants
            seen_tester = seen_tester or present
            if seen_tester and not present:
                print("stand-in: the tester left; the run ends", flush=True)
                break
            if not voice_io:
                await asyncio.sleep(0.2)
                continue
            quiet = voice["last"] is not None and time.monotonic() - voice["last"] > 1.2
            if quiet and not voice["answered"]:
                heard = voice["last"] - voice["since"]
                voice.update(answered=True, since=None)
                for i in range(0, tone.size, n):
                    await source.capture_frame(rtc.AudioFrame(tone[i:i + n].tobytes(), sr, 1, n))
                await say(f"stand-in: I heard {heard:.1f} s of voice and answered with a tone")
            else:
                await source.capture_frame(rtc.AudioFrame(silence.tobytes(), sr, 1, n))
    finally:
        await room.disconnect()


if __name__ == "__main__":
    asyncio.run(main())
