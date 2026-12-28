"""Fail-closed room lifecycle for one explicitly paired tester and camera."""

from __future__ import annotations

import asyncio
import json
import logging
import re
import time
from dataclasses import dataclass
from typing import Protocol

from livekit import rtc

from . import vision_core as core

logger = logging.getLogger(core.AGENT_NAME)
SETUP_LIMIT_S = 60.0
ROOM_LIMIT_S = 15 * 60.0


@dataclass(frozen=True)
class Tester:
    identity: str
    sid: str

    def __post_init__(self) -> None:
        if not re.fullmatch(r"guest-(?:[a-z0-9-]{1,24}-)?[0-9a-f]{8}", self.identity):
            raise ValueError("pair with the browser's exact open-call guest identity")
        if not re.fullmatch(r"PA_[a-zA-Z0-9]{1,64}", self.sid):
            raise ValueError("pair with the browser's exact current participant SID")

    def matches(self, participant: rtc.RemoteParticipant) -> bool:
        return participant.identity == self.identity and participant.sid == self.sid


class TesterMatch(Protocol):
    @property
    def identity(self) -> str: ...

    def matches(self, participant: rtc.RemoteParticipant) -> bool: ...


class PairedCall:
    def __init__(
        self,
        room: rtc.Room,
        tester: TesterMatch,
        infer,
        *,
        inference_timeout_s: float,
        camera_stall_s: float | None = None,
    ):
        self.room = room
        self.tester = tester
        self.camera_stall_s = camera_stall_s
        self.arrived = False
        self.selected: rtc.RemoteTrackPublication | None = None
        self.track: rtc.Track | None = None
        self.ring: core.FrameRing[rtc.VideoFrame] | None = None
        self.stream_task: asyncio.Task[None] | None = None
        self.ended = asyncio.Event()
        self.ready_or_ended = asyncio.Event()
        self.close_reason: str | None = None
        self.conversation = core.Conversation(
            infer, self.publish, inference_timeout_s=inference_timeout_s
        )

    def attach(self) -> None:
        for event in (
            "participant_connected",
            "track_published",
            "track_unpublished",
            "track_muted",
            "track_unmuted",
        ):
            self.room.on(event, self.refresh)
        self.room.on("participant_disconnected", self.on_participant_disconnected)
        self.room.on("track_subscribed", self.on_subscribed)
        self.room.on("track_unsubscribed", self.on_unsubscribed)
        self.room.on("reconnecting", lambda *_: self.stop("rtc_reconnect"))
        self.room.on("reconnected", lambda *_: self.stop("rtc_reconnect"))
        self.room.on("disconnected", lambda *_: self.stop("room_disconnected"))
        self.room.on("data_received", self.on_data)

    def on_participant_disconnected(self, *_) -> None:
        self.stop("participant_left")

    def stop(self, reason: str) -> None:
        if self.ended.is_set():
            return
        self.close_reason = reason
        # Invalidate synchronously during the RTC callback, before yielding to any
        # pending answer. The main task disconnects even if HTTP is still unwinding.
        self.ended.set()
        self.ready_or_ended.set()
        self.conversation.invalidate()
        if self.ring is not None:
            self.ring.frames.clear()
            self.ring = None
        if self.stream_task is not None and self.stream_task is not asyncio.current_task():
            self.stream_task.cancel()
        self.selected = None
        self.track = None
        logger.info("pair_closed reason=%s", reason)

    def refresh(self, *_) -> None:
        if self.ended.is_set():
            return
        participants = list(self.room.remote_participants.values())
        if not participants:
            if self.arrived:
                self.stop("participant_left")
            return
        if len(participants) != 1 or not self.tester.matches(participants[0]):
            self.stop("unexpected_participant")
            return
        self.arrived = True
        cameras = [
            pub
            for pub in participants[0].track_publications.values()
            if pub.source == rtc.TrackSource.SOURCE_CAMERA
        ]
        if len(cameras) > 1:
            self.stop("ambiguous_camera")
            return
        camera = cameras[0] if cameras else None
        if self.selected is not None:
            if (
                camera is not self.selected
                or camera.muted
                or (
                    self.track is not None
                    and (not camera.subscribed or camera.track is not self.track)
                )
            ):
                self.stop("camera_changed")
        elif camera is not None and not camera.muted:
            self.selected = camera
            if camera.subscribed and camera.track is not None:
                self.on_subscribed(camera.track, camera, participants[0])
            else:
                camera.set_subscribed(True)

    def on_subscribed(self, track, publication, participant) -> None:
        if self.ended.is_set() or publication is not self.selected:
            return
        if not self.tester.matches(participant) or (
            self.track is not None and track is not self.track
        ):
            self.stop("camera_changed")
            return
        if self.track is None:
            self.track = track
            self.ring = core.FrameRing()
            self.stream_task = asyncio.create_task(self.consume(track, self.ring))

    def on_unsubscribed(self, _track, publication, _participant) -> None:
        if publication is self.selected:
            self.stop("camera_unsubscribed")

    async def consume(self, track, ring: core.FrameRing[rtc.VideoFrame]) -> None:
        stream = None
        try:
            stream = rtc.VideoStream.from_track(
                track=track, capacity=2, format=rtc.VideoBufferType.RGB24
            )
            loop = asyncio.get_running_loop()
            async with asyncio.timeout(None) as stall:
                async for event in stream:
                    frame = event.frame
                    if 0 < frame.width * frame.height <= core.MAX_FRAME_PIXELS:
                        ring.append(time.monotonic(), frame)
                        if self.camera_stall_s is not None:
                            stall.reschedule(loop.time() + self.camera_stall_s)
                        if not self.ready_or_ended.is_set():
                            self.ready_or_ended.set()
                            logger.info("camera_ready")
            self.stop("camera_stream_ended")
        except TimeoutError:
            self.stop("camera_stream_stalled")
        except Exception:  # noqa: BLE001 — do not log RTC SDK exception text.
            self.stop("camera_stream_failed")
        finally:
            if stream is not None:
                await stream.aclose()

    def on_data(self, packet: rtc.DataPacket) -> None:
        arrived = time.monotonic()
        if (
            packet.topic != core.CHAT_TOPIC
            or packet.participant is None
            or not self.tester.matches(packet.participant)
        ):
            return
        self.refresh()
        if self.ended.is_set() or self.ring is None or not self.ring.frames:
            return
        if question := core.chat_question(packet.data):
            self.conversation.start(question, arrived, self.ring)

    async def publish(self, text: str) -> None:
        # Recheck exact RTC membership and camera just before handing a packet to
        # LiveKit. LiveKit routes data to identities, not SIDs; the current SID
        # must still be the pinned one and no broadcast is ever attempted.
        self.refresh()
        if self.ended.is_set() or self.ring is None:
            raise RuntimeError("pair expired")
        await self.room.local_participant.publish_data(
            json.dumps({"text": text, "ts": int(time.time() * 1000)}),
            reliable=True,
            topic=core.CHAT_TOPIC,
            destination_identities=[self.tester.identity],
        )

    async def wait(self, *, setup_s: float = SETUP_LIMIT_S, room_s: float = ROOM_LIMIT_S) -> None:
        try:
            async with asyncio.timeout(room_s):
                try:
                    async with asyncio.timeout(setup_s):
                        await self.ready_or_ended.wait()
                except TimeoutError:
                    self.stop("pairing_timeout")
                await self.ended.wait()
        except TimeoutError:
            self.stop("room_time_limit")

    async def close(self) -> None:
        self.stop("room_exit")
        await self.conversation.close()
        if self.stream_task is not None:
            await asyncio.gather(self.stream_task, return_exceptions=True)
