"""Opt-in real RTC smoke on an isolated localhost server and synthetic CPU model."""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import os
import secrets
import socket
import tempfile
from datetime import timedelta
from pathlib import Path

from livekit import api, rtc

from agent import vision_ci as ci
from agent import vision_core as core


def free_port(kind):
    with socket.socket(socket.AF_INET, kind) as listener:
        listener.bind(("127.0.0.1", 0))
        return listener.getsockname()[1]


async def wait_listening(port, server):
    async with asyncio.timeout(10):
        while server.returncode is None:
            try:
                _, writer = await asyncio.open_connection("127.0.0.1", port)
                writer.close()
                await writer.wait_closed()
                return
            except OSError:
                await asyncio.sleep(0.2)
    raise RuntimeError("local smoke server did not start")


async def exercise(base, port, key, secret):
    url, room_name = f"ws://127.0.0.1:{port}", "vision-smoke"
    agent_id, tester_id = "agent-smoke", "tester-smoke"

    def synthetic_token(identity, publish):
        return (
            api.AccessToken(key, secret)
            .with_identity(identity)
            .with_ttl(timedelta(minutes=3))
            .with_grants(
                api.VideoGrants(
                    room_join=True,
                    room=room_name,
                    can_publish=publish,
                    can_subscribe=True,
                    can_publish_data=True,
                )
            )
            .to_jwt()
        )

    env = {
        "LIVEKIT_URL": url,
        "LIVEKIT_TOKEN": synthetic_token(agent_id, False),
        "RS_ROOM": room_name,
        "RS_PARTICIPANT_IDENTITY": agent_id,
        "RS_TESTER_IDENTITY": tester_id,
        "RS_SESSION_ID": "fixture-backend-session",
        "MODEL_DIR": str(base),
    }
    settings = ci.Settings.from_env(env)
    tester = rtc.Room()
    ready = asyncio.Event()
    replies = asyncio.Queue()
    order = []
    diagnostics = []

    class Events(logging.Handler):
        def emit(self, record):
            message = record.getMessage()
            assert "synthetic-stderr-must-not-escape" not in message
            if message.startswith("model_runtime "):
                diagnostics.append(message)
            if message.startswith("model_warmup_complete token_remaining_s="):
                assert 0 < int(message.split("=", 1)[1]) <= 180
                message = "model_warmup_complete"
            if message in ("model_warmup_complete", "room_joined", "camera_ready"):
                order.append(message)
                if message == "camera_ready":
                    ready.set()

    observer = Events()
    logger = logging.getLogger(core.AGENT_NAME)
    logger.setLevel(logging.INFO)
    logger.addHandler(observer)

    @tester.on("data_received")
    def received(packet):
        if packet.topic == core.CHAT_TOPIC and packet.participant is not None:
            assert packet.participant.identity == agent_id
            replies.put_nowait(json.loads(packet.data)["text"])

    task = feed = None
    source = None
    try:
        async with asyncio.timeout(40):
            await tester.connect(url, synthetic_token(tester_id, True))
            source = rtc.VideoSource(160, 120)
            track = rtc.LocalVideoTrack.create_video_track("synthetic-camera", source)
            await tester.local_participant.publish_track(
                track, rtc.TrackPublishOptions(source=rtc.TrackSource.SOURCE_CAMERA)
            )
            pixels = bytes((0, 0, 230)) * (160 * 120)

            async def capture():
                while True:
                    source.capture_frame(
                        rtc.VideoFrame(160, 120, rtc.VideoBufferType.RGB24, pixels)
                    )
                    await asyncio.sleep(0.07)

            feed = asyncio.create_task(capture())
            task = asyncio.create_task(ci.run(settings, model_module="tests.vision_ci_double"))
            await ready.wait()
            assert order == ["model_warmup_complete", "room_joined", "camera_ready"]
            await tester.local_participant.publish_data(
                b'{"text":"What color is visible?"}',
                reliable=True,
                topic=core.CHAT_TOPIC,
                destination_identities=[agent_id],
            )
            assert await replies.get() == "Blue."
            await tester.disconnect()
            await asyncio.wait_for(task, 8)
            assert diagnostics == [
                "model_runtime torch=unavailable cuda=unavailable capability=unavailable"
            ]
    finally:
        for running in (task, feed):
            if running is not None:
                running.cancel()
                await asyncio.gather(running, return_exceptions=True)
        await tester.disconnect()
        if source is not None:
            await source.aclose()
        logger.removeHandler(observer)


async def smoke(binary):
    os.umask(0o077)
    with tempfile.TemporaryDirectory(prefix="vision-rtc-smoke-") as tmp:
        base = Path(tmp)
        port, udp = free_port(socket.SOCK_STREAM), free_port(socket.SOCK_DGRAM)
        key, secret = secrets.token_hex(12), secrets.token_hex(32)
        config = base / "rtc.yaml"
        config.write_text(
            f"port: {port}\nbind_addresses: ['127.0.0.1']\nrtc:\n  tcp_port: 0\n"
            f"  udp_port: {udp}\n  node_ip: 127.0.0.1\n  use_external_ip: false\n"
            f"keys:\n  {key}: {secret}\nlogging:\n  level: error\n",
            encoding="utf-8",
        )
        server = await asyncio.create_subprocess_exec(
            binary,
            "--config",
            str(config),
            env={"PATH": os.defpath, "HOME": tmp},
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.DEVNULL,
        )
        try:
            await wait_listening(port, server)
            await exercise(base, port, key, secret)
        finally:
            await ci.stop_model(server)
    print("Local token-mode smoke passed: warmup, scoped RTC camera/chat, reply, hangup and reap.")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--livekit-server", type=Path, required=True)
    args = parser.parse_args()
    logging.getLogger("livekit").disabled = True
    asyncio.run(smoke(str(args.livekit_server.resolve(strict=True))))


if __name__ == "__main__":
    main()
