"""Opt-in typed vision participant or standalone offline model check."""

from __future__ import annotations

import asyncio
import base64
import json
import logging
import os
import re
import signal
import socket
import sys
import time
from collections.abc import Mapping
from contextlib import asynccontextmanager, suppress
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urlsplit

import httpx
from livekit import rtc

from . import vision_ci_model as diagnostics
from . import vision_core as core
from .vision_client import ModelClient
from .vision_pair import ROOM_LIMIT_S, PairedCall

logger = logging.getLogger(core.AGENT_NAME)
ROOM_TOKEN_LIMIT_S = 15 * 60
MODEL_WARMUP_LIMIT_S = 8 * 60
INFERENCE_LIMIT_S = 45.0
CAMERA_STALL_S = 2.0
HANGUP_GRACE_S = 3.0
# These stop the call immediately; only the accounting of its exit may wait.
HANGUP_PRELUDES = frozenset(
    {
        "camera_unpublished",
        "camera_unsubscribed",
        "camera_stream_ended",
        "participant_left",
    }
)
DIAGNOSTIC_LINE_BYTES = 128
DIAGNOSTIC_READ_BYTES = 4096
DIAGNOSTIC_FLUSH_S = 0.5
CHECK_CLEANUP_S = 6.0
SID = re.compile(r"PA_[A-Za-z0-9]{1,64}\Z")
JWT = re.compile(r"[A-Za-z0-9_-]+\.([A-Za-z0-9_-]+)\.[A-Za-z0-9_-]+\Z")
REQUIRED = (
    "LIVEKIT_URL",
    "LIVEKIT_TOKEN",
    "RS_ROOM",
    "RS_PARTICIPANT_IDENTITY",
    "RS_TESTER_IDENTITY",
    "RS_SESSION_ID",
    "MODEL_DIR",
)
# The managed room server validates token signatures. This is an independent
# local refusal check: never transmit a token apparently granting wider access.
ROOM_PERMISSIONS = {
    "roomJoin": True,
    "canPublish": False,
    "canSubscribe": True,
    "canPublishData": True,
}
DISABLED_VIDEO = {
    "agent",
    "roomAdmin",
    "roomList",
    "roomCreate",
    "roomRecord",
    "ingressAdmin",
    "canManageAgentSession",
    "canSubscribeMetrics",
    "canUpdateOwnMetadata",
    "hidden",
    "recorder",
}
CLAIMS = {
    "sub",
    "exp",
    "iss",
    "nbf",
    "iat",
    "jti",
    "aud",
    "video",
    "name",
    "metadata",
    "attributes",
}


class Refused(ValueError):
    """Sanitized configuration or lifecycle refusal."""


def exact_label(value: str) -> bool:
    return 0 < len(value) <= 255 and value.isprintable() and value == value.strip()


def signal_url(value: str) -> str:
    if not exact_label(value) or any(c.isspace() for c in value):
        raise Refused("invalid signaling URL")
    parsed = urlsplit(value)
    if (
        parsed.scheme not in {"ws", "wss"}
        or not parsed.hostname
        or parsed.username is not None
        or parsed.password is not None
        or parsed.path not in {"", "/"}
        or "?" in value
        or "#" in value
        or "\\" in value
        or parsed.port == 0
    ):
        raise Refused("invalid signaling URL")
    if parsed.scheme == "ws":
        return core.loopback_url(value, {"ws"})
    return value.rstrip("/")


def unique_object(pairs):
    result = dict(pairs)
    if len(pairs) != len(result):
        raise ValueError("duplicate token claim")
    return result


def token_expiry(token: str, room: str, identity: str, now: float) -> int:
    match = JWT.fullmatch(token) if len(token) <= 8192 else None
    if not match:
        raise Refused("invalid room token")
    payload = match[1]
    try:
        claims = json.loads(
            base64.b64decode(payload + "=" * (-len(payload) % 4), altchars=b"-_", validate=True),
            object_pairs_hook=unique_object,
        )
    except (ValueError, RecursionError):
        raise Refused("invalid room token") from None
    if not isinstance(claims, dict) or claims.keys() - CLAIMS or claims.get("sub") != identity:
        raise Refused("unexpected room token claims")
    exp = claims.get("exp")
    if type(exp) is not int or not now < exp <= now + ROOM_TOKEN_LIMIT_S:
        raise Refused("expected an unexpired short-lived room token")
    video = claims.get("video")
    if (
        not isinstance(video, dict)
        or video.get("room") != room
        or any(video.get(k) is not value for k, value in ROOM_PERMISSIONS.items())
        or any(video.get(k, False) is not False for k in DISABLED_VIDEO)
        or video.get("canPublishSources", []) != []
        or video.keys() - (ROOM_PERMISSIONS.keys() | DISABLED_VIDEO | {"room", "canPublishSources"})
    ):
        raise Refused("unexpected room permissions")
    return exp


@dataclass(frozen=True)
class Settings:
    url: str
    token: str = field(repr=False)
    room: str
    identity: str
    tester: str
    session_id: str = field(repr=False)
    model_dir: Path
    expires_at: int

    @classmethod
    def from_env(cls, env: Mapping[str, str]) -> Settings:
        url, token, room, identity, tester, session_id, model = (
            env.get(name, "") for name in REQUIRED
        )
        if not all(exact_label(value) for value in (room, identity, tester, session_id)):
            raise Refused("missing or invalid room/session settings")
        # Agent prefix is used by the call UI when the last human hangs up.
        if identity == "agent" or not identity.startswith("agent") or tester.startswith("agent"):
            raise Refused("expected distinct agent and tester identities")
        parsed_url = signal_url(url)
        model_dir = Path(model)
        if not model_dir.is_absolute() or not model_dir.is_dir():
            raise Refused("MODEL_DIR must be an absolute local directory")
        expires = token_expiry(token, room, identity, time.time())
        return cls(parsed_url, token, room, identity, tester, session_id, model_dir, expires)


@dataclass
class IdentityPin:
    identity: str
    sid: str | None = None

    def observe(self, participant: rtc.RemoteParticipant) -> bool:
        if (
            participant.identity != self.identity
            or participant.kind != rtc.ParticipantKind.PARTICIPANT_KIND_STANDARD
            or not SID.fullmatch(participant.sid)
        ):
            return False
        if self.sid is None:
            self.sid = participant.sid
        return self.matches(participant)

    def matches(self, participant: rtc.RemoteParticipant) -> bool:
        return self.sid is not None and (participant.identity, participant.sid) == (
            self.identity,
            self.sid,
        )


class ScopedCall(PairedCall):
    def __init__(self, room, settings, infer):
        self.pin = IdentityPin(settings.tester)
        super().__init__(
            room,
            self.pin,
            infer,
            inference_timeout_s=INFERENCE_LIMIT_S,
            camera_stall_s=CAMERA_STALL_S,
        )
        self.expected_room = settings.room
        self.expected_self = settings.identity
        self.self_sid = None
        self.camera_sid = None
        self.tester_departed = False
        self.departure_resolved = asyncio.Event()

    def stop(self, reason: str) -> None:
        if reason not in HANGUP_PRELUDES:
            self.departure_resolved.set()
        super().stop(reason)

    def on_participant_disconnected(self, participant=None) -> None:
        if (
            not self.departure_resolved.is_set()
            and participant is not None
            and self.pin.matches(participant)
            and self.location_matches()
            and not self.room.remote_participants  # SDK removes the departing peer before the callback.
        ):
            self.tester_departed = True
            self.departure_resolved.set()
            self.stop("participant_left")
        else:
            self.stop("unexpected_participant")

    def location_matches(self) -> bool:
        if self.room.connection_state != rtc.ConnectionState.CONN_CONNECTED:
            return False
        local = self.room.local_participant
        return (
            local.identity == self.expected_self
            and local.sid == self.self_sid
            and self.room.name == self.expected_room
        )

    def activate(self) -> bool:
        if self.ended.is_set() or self.self_sid is not None:
            return False
        if self.room.connection_state != rtc.ConnectionState.CONN_CONNECTED:
            self.stop("room_scope_mismatch")
            return False
        self.self_sid = self.room.local_participant.sid
        if not SID.fullmatch(self.self_sid) or not self.location_matches():
            self.stop("room_scope_mismatch")
            return False
        self.refresh()
        return not self.ended.is_set()

    def refresh(self, *_) -> None:
        # Callbacks are armed before connecting, but don't subscribe before
        # the actual room and local participant have been verified.
        if self.self_sid is None:
            return
        if self.ended.is_set():
            # A replacement or room change during the grace window cannot
            # turn an earlier camera failure into a confirmed hang-up.
            if not self.departure_resolved.is_set() and (
                not self.location_matches()
                or any(not self.pin.matches(p) for p in self.room.remote_participants.values())
            ):
                self.stop("room_scope_changed")
            return
        if not self.location_matches():
            self.stop("room_scope_changed")
            return
        if (
            self.ring
            and self.ring.frames
            and time.monotonic() - self.ring.frames[-1][0] > (CAMERA_STALL_S + core.SAMPLE_PERIOD)
        ):
            self.stop("camera_stream_stalled")
            return
        others = list(self.room.remote_participants.values())
        if others:
            if len(others) != 1 or not self.pin.observe(others[0]):
                self.stop("unexpected_participant")
                return
            cameras = [
                pub
                for pub in others[0].track_publications.values()
                if pub.source == rtc.TrackSource.SOURCE_CAMERA
            ]
            if self.selected is not None and not cameras:
                self.stop("camera_unpublished")
                return
            if len(cameras) == 1:
                camera = cameras[0]
                if (
                    not camera.sid
                    or camera.muted
                    or camera.kind != rtc.TrackKind.KIND_VIDEO
                    or (self.camera_sid is not None and self.camera_sid != camera.sid)
                ):
                    self.stop("camera_changed")
                    return
                self.camera_sid = camera.sid
        super().refresh()

    def on_subscribed(self, track, publication, participant) -> None:
        if self.ended.is_set() or publication is not self.selected:
            return
        if not self.location_matches() or track.kind != rtc.TrackKind.KIND_VIDEO:
            self.stop("camera_changed")
            return
        super().on_subscribed(track, publication, participant)


def model_env() -> dict[str, str]:
    # Deliberately not a filtered copy of os.environ. No room inputs, token,
    # proxy, cloud credentials or provider configuration reach the model child.
    return {
        "PATH": os.defpath,
        "HOME": "/tmp",
        "HF_HUB_OFFLINE": "1",
        "TRANSFORMERS_OFFLINE": "1",
        "HF_HUB_DISABLE_TELEMETRY": "1",
        "TOKENIZERS_PARALLELISM": "false",
        "PYTHONUNBUFFERED": "1",
        "PYTHONDONTWRITEBYTECODE": "1",
    }


async def drain_model_stderr(reader: asyncio.StreamReader) -> None:
    pending = b""
    discard = False
    seen_runtime = seen_failure = False
    while block := await reader.read(DIAGNOSTIC_READ_BYTES):
        for index, part in enumerate(block.split(b"\n")):
            if index:
                # Newline terminated the previous piece. Never treat a suffix of
                # an oversized line (or an unterminated tail at EOF) as a record.
                if not discard:
                    if not seen_runtime and (match := diagnostics.RUNTIME_LINE.fullmatch(pending)):
                        seen_runtime = True
                        logger.info(
                            "model_runtime torch=%s cuda=%s capability=%s",
                            *(value.decode("ascii") for value in match.groups()),
                        )
                    elif not seen_failure and (
                        match := diagnostics.FAILURE_LINE.fullmatch(pending)
                    ):
                        seen_failure = True
                        logger.error(
                            "model_startup_failed reason=%s exception=%s",
                            *(value.decode("ascii") for value in match.groups()),
                        )
                pending, discard = b"", False
            if not discard:
                if len(pending) + len(part) > DIAGNOSTIC_LINE_BYTES:
                    pending, discard = b"", True
                else:
                    pending += part
        # Keep connect, warmup timeout, and cancellation responsive under noise.
        await asyncio.sleep(0)


@asynccontextmanager
async def model_diagnostics():
    # Use a separate transport so child.wait() does not depend on stderr EOF
    # (e.g. a library descendant holding a copy of the writer open).
    rfd, wfd = os.pipe()
    with os.fdopen(rfd, "rb", buffering=0) as read, os.fdopen(wfd, "wb", buffering=0) as write:
        reader = asyncio.StreamReader(limit=DIAGNOSTIC_READ_BYTES)
        transport, _ = await asyncio.get_running_loop().connect_read_pipe(
            lambda: asyncio.StreamReaderProtocol(reader), read
        )
        draining = asyncio.create_task(drain_model_stderr(reader))
        try:
            yield write
        finally:
            write.close()
            try:
                await asyncio.wait({draining}, timeout=DIAGNOSTIC_FLUSH_S)
            finally:
                transport.close()
                draining.cancel()
                await asyncio.gather(draining, return_exceptions=True)


async def start_model(
    model_dir: Path, module: str, *, stderr: int
) -> tuple[asyncio.subprocess.Process, str]:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as listener:
        listener.bind(("127.0.0.1", 0))
        port = listener.getsockname()[1]
        fd = listener.fileno()
        child = await asyncio.create_subprocess_exec(
            sys.executable,
            "-B",
            "-m",
            module,
            "--listen-fd",
            str(fd),
            "--model-dir",
            str(model_dir),
            env=model_env(),
            pass_fds=(fd,),
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.DEVNULL,
            stderr=stderr,
        )
    return child, f"http://127.0.0.1:{port}"


async def wait_ready(http: httpx.AsyncClient, url: str, child, expires_at: int) -> None:
    until = min(MODEL_WARMUP_LIMIT_S, expires_at - time.time())
    try:
        async with asyncio.timeout(until):
            while child.returncode is None:
                try:
                    answer = await http.get(f"{url}/health", timeout=1.0)
                    if answer.status_code == 200 and answer.json() == {"ready": True}:
                        return
                except (httpx.HTTPError, ValueError):
                    pass
                await asyncio.sleep(0.25)
    except TimeoutError:
        raise Refused("model warmup or token expired") from None
    raise Refused("local model exited during startup")


async def stop_model(child) -> None:
    if child.returncode is None:
        try:
            child.terminate()
        except ProcessLookupError:
            pass
        try:
            await asyncio.wait_for(child.wait(), 3)
        except TimeoutError:
            try:
                child.kill()
            except ProcessLookupError:
                pass
    await child.wait()


async def join(settings: Settings, infer, child, *, room_factory=rtc.Room) -> None:
    room = room_factory()
    pair = ScopedCall(room, settings, infer)
    pair.attach()
    tasks = []
    try:
        if settings.expires_at <= time.time() or child.returncode is not None:
            raise Refused("model or room token unavailable")
        async with asyncio.timeout(min(15, settings.expires_at - time.time())):
            await room.connect(
                settings.url, settings.token, options=rtc.RoomOptions(auto_subscribe=False)
            )
        if settings.expires_at <= time.time() or child.returncode is not None:
            raise Refused("model or room token unavailable")
        if not pair.activate():
            raise Refused("room or participant did not match pairing")
        logger.info("room_joined")
        room_s = min(ROOM_LIMIT_S, settings.expires_at - time.time())
        room_deadline = time.monotonic() + room_s
        tasks = [
            asyncio.create_task(pair.wait(room_s=room_s)),
            asyncio.create_task(child.wait()),
        ]
        done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
        if tasks[1] in done:
            pair.stop("model_exited")
            raise Refused("local model exited")
        tasks[0].result()
        if pair.close_reason in HANGUP_PRELUDES and not pair.departure_resolved.is_set():
            # SDK media teardown can arrive before the pinned tester's departure.
            # stop() already invalidated chat, frames and any pending answer.
            remaining = min(
                HANGUP_GRACE_S, room_deadline - time.monotonic(), settings.expires_at - time.time()
            )
            if remaining > 0:
                with suppress(TimeoutError):
                    async with asyncio.timeout(remaining):
                        await pair.departure_resolved.wait()
        if (
            not pair.tester_departed
            or child.returncode is not None
            or tasks[1].done()
            or time.monotonic() >= room_deadline
            or settings.expires_at <= time.time()
        ):
            raise Refused("tester departure not confirmed")
        logger.info("tester_departure_confirmed")
    finally:
        pair.stop("room_exit")
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        try:
            async with asyncio.timeout(5):
                await room.disconnect()
        finally:
            await pair.close()


async def run(settings: Settings, *, model_module: str = "agent.vision_ci_model") -> None:
    async with model_diagnostics() as stderr:
        child, url = await start_model(settings.model_dir, model_module, stderr=stderr.fileno())
        try:
            stderr.close()
            async with httpx.AsyncClient(trust_env=False, follow_redirects=False) as http:
                await wait_ready(http, url, child, settings.expires_at)
                remaining_s = max(0, int(settings.expires_at - time.time()))
                logger.info("model_warmup_complete token_remaining_s=%d", remaining_s)
                await join(settings, ModelClient(http, url, INFERENCE_LIMIT_S).answer, child)
        finally:
            await stop_model(child)


async def run_interruptible(settings: Settings) -> None:
    loop = asyncio.get_running_loop()
    task = asyncio.current_task()
    loop.add_signal_handler(signal.SIGTERM, task.cancel)
    try:
        await run(settings)
    finally:
        loop.remove_signal_handler(signal.SIGTERM)


async def run_check(model_dir: Path, *, model_module: str = "agent.vision_ci_model") -> str | None:
    """Return a fixed failure code, or None after warmup confirmation and reap."""
    rfd, wfd = os.pipe()
    with os.fdopen(rfd, "rb", buffering=0) as ack, os.fdopen(wfd, "wb", buffering=0) as writer:
        os.set_blocking(ack.fileno(), False)
        async with model_diagnostics() as stderr:
            child = None
            try:
                async with asyncio.timeout(MODEL_WARMUP_LIMIT_S):
                    fd = writer.fileno()
                    child = await asyncio.create_subprocess_exec(
                        sys.executable,
                        "-B",
                        "-m",
                        model_module,
                        "--check-fd",
                        str(fd),
                        "--model-dir",
                        str(model_dir),
                        env=model_env(),
                        pass_fds=(fd,),
                        stdin=asyncio.subprocess.DEVNULL,
                        stdout=asyncio.subprocess.DEVNULL,
                        stderr=stderr.fileno(),
                    )
                    writer.close()
                    stderr.close()
                    if await child.wait() != 0:
                        return "child_failed"
                    # Exit zero alone (or a success-looking log) is not proof.
                    # Read only after the exact child has exited; never wait for
                    # EOF if a descendant inherited the descriptor by accident.
                    if ack.read(len(diagnostics.CHECK_ACK) + 1) != diagnostics.CHECK_ACK:
                        return "warmup_unconfirmed"
            except TimeoutError:
                return "timeout"
            finally:
                if child is not None:
                    async with asyncio.timeout(CHECK_CLEANUP_S):
                        await stop_model(child)
    return None


async def check_interruptible(model_dir: Path) -> str | None:
    loop = asyncio.get_running_loop()
    task = asyncio.current_task()
    loop.add_signal_handler(signal.SIGTERM, task.cancel)
    try:
        return await run_check(model_dir)
    finally:
        loop.remove_signal_handler(signal.SIGTERM)


def check_main() -> int:
    # Refuse on presence, even empty. Never inspect or pass through the values.
    if any(name.startswith(("LIVEKIT_", "RS_")) for name in os.environ):
        logger.error("model_check_failed reason=room_inputs_present")
        return 1
    model_dir = Path(os.environ.get("MODEL_DIR", ""))
    if not model_dir.is_absolute():
        logger.error("model_check_failed reason=invalid_model_dir")
        return 1
    try:
        result = asyncio.run(check_interruptible(model_dir))
    except (KeyboardInterrupt, asyncio.CancelledError):
        logger.error("model_check_failed reason=interrupted")
        return 130
    except TimeoutError:
        logger.error("model_check_failed reason=cleanup_timeout")
        return 1
    except Exception as exc:  # noqa: BLE001 — never print paths or SDK messages.
        logger.error(
            "model_check_failed reason=launcher_failed exception=%s",
            diagnostics.safe_exception_name(exc),
        )
        return 1
    if result is not None:
        logger.error("model_check_failed reason=%s", result)
        return 1
    print("VISION_MODEL_CHECK status=ok", flush=True)
    return 0


def main() -> int:
    os.umask(0o077)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    for name in ("livekit", "httpx", "httpcore"):
        logging.getLogger(name).handlers = [logging.NullHandler()]
        logging.getLogger(name).propagate = False
    if sys.argv[1:] == ["--check"]:
        return check_main()
    # Don't forward the launch environment to any child or print it in errors.
    token = os.environ.pop("LIVEKIT_TOKEN", "")
    try:
        if len(sys.argv) != 1:
            raise Refused("expected no arguments for room mode or exactly --check")
        env = {name: os.environ.get(name, "") for name in REQUIRED if name != "LIVEKIT_TOKEN"}
        settings = Settings.from_env(env | {"LIVEKIT_TOKEN": token})
        asyncio.run(run_interruptible(settings))
    except (KeyboardInterrupt, asyncio.CancelledError):
        return 130
    except Refused as exc:
        logger.error("startup_or_session_refused: %s", exc)
        return 1
    except Exception as exc:  # noqa: BLE001 — SDK and runtime errors may contain secrets.
        logger.error("startup_or_session_failed type=%s", diagnostics.safe_exception_name(exc))
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
