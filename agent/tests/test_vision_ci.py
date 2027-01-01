"""Offline token-launcher tests: no credentials, server, or model weights."""

import asyncio
import base64
import json
import os
import sys
import time
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, Mock

import pytest
from livekit import rtc

from agent import vision_ci as ci
from agent import vision_ci_model as ci_model
from agent import vision_core as core
from agent.vision_model import MAX_REPLY_TOKENS, MAX_SOFT_TOKENS, Gemma


def jwt_shape(claims):
    # A deliberately unsigned placeholder accepted only by the local scope check.
    data = base64.urlsafe_b64encode(json.dumps(claims).encode()).decode().rstrip("=")
    return f"fixture.{data}.unsigned"


def inputs(tmp_path, **overrides):
    now = int(time.time())
    claims = {
        "sub": "agent-example",
        "exp": now + 300,
        "video": {"room": "example-room", **ci.ROOM_PERMISSIONS},
    }
    video = overrides.pop("video", {})
    claims["video"].update(video)
    claims.update(overrides)
    return {
        "LIVEKIT_URL": "ws://127.0.0.1:7770",
        "LIVEKIT_TOKEN": jwt_shape(claims),
        "RS_ROOM": "example-room",
        "RS_PARTICIPANT_IDENTITY": "agent-example",
        "RS_TESTER_IDENTITY": "paired-example",
        "RS_SESSION_ID": "backend-session-example",
        "MODEL_DIR": str(tmp_path),
    }


def test_exact_env_contract_and_no_token_in_repr(tmp_path):
    env = inputs(tmp_path)
    settings = ci.Settings.from_env(env)
    assert set(env) == set(ci.REQUIRED)
    assert settings.tester == "paired-example"
    assert settings.session_id == "backend-session-example"
    assert env["LIVEKIT_TOKEN"] not in repr(settings)
    assert env["RS_SESSION_ID"] not in repr(settings)
    for name in ci.REQUIRED:
        with pytest.raises(ValueError):
            ci.Settings.from_env({k: v for k, v in env.items() if k != name})


@pytest.mark.parametrize(
    "changes",
    [
        {"video": {"room": "different-room"}},
        {"video": {"roomAdmin": True}},
        {"video": {"roomCreate": True}},
        {"video": {"roomList": True}},
        {"video": {"canPublish": True}},
        {"video": {"canPublishSources": ["camera"]}},
        {"video": {"canSubscribe": 1}},
        {"video": {"canPublishData": False}},
        {"video": {"destinationRoom": "another-room"}},
        {"inference": {"perform": True}},
        {"sip": {"call": True}},
        {"roomConfig": {"agents": [{"agentName": "not-this-participant"}]}},
        {"sub": "agent-wrong"},
        {"exp": 0},
        {"exp": 9999999999},
    ],
)
def test_scoped_token_refuses_wider_or_wrong_claims(tmp_path, changes):
    with pytest.raises(ci.Refused):
        ci.Settings.from_env(inputs(tmp_path, **changes))


@pytest.mark.parametrize(
    "url",
    [
        "http://example.invalid",
        "ws://example.invalid",
        "wss://a@example.invalid",
        "wss://example.invalid?",
        "wss://example.invalid#",
        "wss://example.invalid/not-signaling",
        "wss://example.invalid\\host.invalid",
        "wss://example.invalid\n",
    ],
)
def test_url_refuses_insecure_or_credentialed_signaling(url):
    with pytest.raises(ValueError):
        ci.signal_url(url)


def test_reserved_agent_identity_refused_even_with_matching_token(tmp_path):
    env = inputs(tmp_path, sub="agent") | {"RS_PARTICIPANT_IDENTITY": "agent"}
    with pytest.raises(ci.Refused):
        ci.Settings.from_env(env)


def test_secure_url_is_valid():
    assert ci.signal_url("wss://example.invalid:443/") == "wss://example.invalid:443"


def peer(identity="paired-example", sid="PA_Tester1", *, camera=None):
    return NS(
        identity=identity,
        sid=sid,
        kind=rtc.ParticipantKind.PARTICIPANT_KIND_STANDARD,
        track_publications={camera.sid: camera} if camera else {},
    )


def camera(sid="TR_Camera1", *, muted=False):
    return NS(
        sid=sid,
        source=rtc.TrackSource.SOURCE_CAMERA,
        kind=rtc.TrackKind.KIND_VIDEO,
        muted=muted,
        subscribed=False,
        track=None,
        set_subscribed=Mock(),
    )


class Room:
    def __init__(self, *, guest=None, name="example-room", identity="agent-example"):
        self.name = name
        self.local_participant = NS(identity=identity, sid="PA_Agent1", publish_data=AsyncMock())
        self.connection_state = rtc.ConnectionState.CONN_CONNECTED
        self.remote_participants = {guest.identity: guest} if guest else {}
        self.handlers = {}
        self.calls = []

    def on(self, event, cb):
        self.handlers[event] = cb

    async def connect(self, url, token, options):
        self.calls.append((url, bool(token), options.auto_subscribe))
        self.handlers["participant_connected"]()

    async def disconnect(self):
        self.calls.append("disconnect")


class Child:
    returncode = None

    async def wait(self):
        await asyncio.Event().wait()


@pytest.mark.parametrize("bad", [{"name": "wrong-room"}, {"identity": "agent-wrong"}])
async def test_checks_join_result_before_subscription(tmp_path, bad):
    c = camera()
    room = Room(guest=peer(camera=c), **bad)
    settings = ci.Settings.from_env(inputs(tmp_path))
    infer = AsyncMock()
    with pytest.raises(ci.Refused):
        await ci.join(settings, infer, Child(), room_factory=lambda: room)
    assert room.calls == [(settings.url, True, False), "disconnect"]
    c.set_subscribed.assert_not_called()
    infer.assert_not_called()


@pytest.mark.parametrize(
    ("scenario", "reason", "confirmed"),
    [
        ("leave_first", "participant_left", True),
        ("unsubscribe_first", "camera_unsubscribed", True),
        ("unpublish_first", "camera_unpublished", True),
        ("stream_end_first", "camera_stream_ended", True),
        ("unsubscribe_only", "camera_unsubscribed", False),
        ("wrong_sid", "camera_unsubscribed", False),
        ("reconnect", "camera_unsubscribed", False),
        ("replacement", "camera_unsubscribed", False),
        ("mute_then_leave", "camera_changed", False),
        ("roster_empty_without_event", "participant_left", False),
        ("room_limit", "camera_unsubscribed", False),
    ],
)
async def test_join_hangup_requires_confirmed_pinned_departure(
    tmp_path, monkeypatch, caplog, scenario, reason, confirmed
):
    caplog.set_level("INFO", logger=core.AGENT_NAME)
    cam = camera()
    tester = peer(camera=cam)
    room = Room(guest=tester)
    settings = ci.Settings.from_env(inputs(tmp_path))
    loop = asyncio.get_running_loop()
    handles = []

    def leave(participant=tester):
        room.remote_participants.clear()  # SDK removes the peer before emitting the event.
        room.handlers["participant_disconnected"](participant)

    class EmptyStream:
        aclose = AsyncMock()

        async def __aiter__(self):
            for frame in ():
                yield frame

    def emit_events():
        if scenario == "leave_first":
            leave()
            return
        if scenario == "roster_empty_without_event":
            room.remote_participants.clear()
            room.handlers["track_unpublished"]()
            return
        if scenario == "unpublish_first":
            tester.track_publications.clear()
            room.handlers["track_unpublished"]()
        elif scenario == "stream_end_first":
            cam.subscribed = True
            cam.track = NS(kind=rtc.TrackKind.KIND_VIDEO)
            room.handlers["track_subscribed"](cam.track, cam, tester)
        elif scenario == "mute_then_leave":
            cam.muted = True
            room.handlers["track_muted"]()
            leave()
            return
        else:
            room.handlers["track_unsubscribed"](None, cam, tester)
        if scenario == "wrong_sid":
            leave(peer(sid="PA_Replacement"))
        elif scenario == "reconnect":
            room.handlers["reconnecting"]()
            leave()
        elif scenario == "replacement":
            other = peer(sid="PA_Replacement")
            room.remote_participants = {other.identity: other}
            room.handlers["participant_connected"]()
            leave()
        elif scenario in {"unsubscribe_first", "unpublish_first", "stream_end_first", "room_limit"}:
            handles.append(loop.call_later(0.2 if scenario == "room_limit" else 0.01, leave))

    cam.set_subscribed.side_effect = lambda _: loop.call_soon(emit_events)
    if scenario == "stream_end_first":
        monkeypatch.setattr(rtc.VideoStream, "from_track", lambda **_: EmptyStream())
    if scenario in {"unsubscribe_only", "roster_empty_without_event"}:
        monkeypatch.setattr(ci, "HANGUP_GRACE_S", 0.03)
    if scenario == "room_limit":
        monkeypatch.setattr(ci, "ROOM_LIMIT_S", 0.03)
    infer = AsyncMock()
    try:
        if confirmed:
            await ci.join(settings, infer, Child(), room_factory=lambda: room)
        else:
            with pytest.raises(ci.Refused, match="^tester departure not confirmed$"):
                await ci.join(settings, infer, Child(), room_factory=lambda: room)
    finally:
        for handle in handles:
            handle.cancel()
    assert f"pair_closed reason={reason}" in caplog.messages
    assert ("tester_departure_confirmed" in caplog.messages) is confirmed
    assert room.calls[-1] == "disconnect"
    infer.assert_not_called()


async def test_join_refuses_original_token_if_expired_after_warmup(tmp_path, monkeypatch):
    settings = ci.Settings.from_env(inputs(tmp_path))
    monkeypatch.setattr(ci.time, "time", lambda: settings.expires_at + 0.1)
    room = Room()
    with pytest.raises(ci.Refused, match="token unavailable"):
        await ci.join(settings, AsyncMock(), Child(), room_factory=lambda: room)
    assert room.calls == ["disconnect"]


async def test_pins_observed_rtc_sid_and_directs_replies(tmp_path):
    c = camera()
    guest = peer(camera=c)
    room = Room(guest=guest)
    settings = ci.Settings.from_env(inputs(tmp_path))
    call = ci.ScopedCall(room, settings, AsyncMock())
    call.attach()
    room.handlers["participant_connected"]()
    c.set_subscribed.assert_not_called()
    assert call.activate()
    c.set_subscribed.assert_called_once_with(True)
    assert call.pin.sid == guest.sid and call.pin.sid != settings.session_id
    call.ring = core.FrameRing()
    await call.publish("test reply")
    assert room.local_participant.publish_data.await_args.kwargs == {
        "reliable": True,
        "topic": "chat",
        "destination_identities": [settings.tester],
    }
    new_guest = peer(sid="PA_Tester2", camera=c)
    room.remote_participants = {new_guest.identity: new_guest}
    with pytest.raises(RuntimeError):
        await call.publish("not sent")
    assert call.ended.is_set()
    assert call.pin.sid == guest.sid
    room.local_participant.publish_data.assert_awaited_once()


@pytest.mark.parametrize(
    "event", ["mute", "camera", "unsubscribed", "extra", "left", "reconnecting"]
)
async def test_scope_losses_clear_history_and_cancel(tmp_path, event):
    cam = camera()
    paired = peer(camera=cam)
    room = Room(guest=paired)
    call = ci.ScopedCall(room, ci.Settings.from_env(inputs(tmp_path)), AsyncMock())
    call.attach()
    assert call.activate()
    call.ring = core.FrameRing()
    call.ring.append(time.monotonic(), "fixture-frame")
    call.conversation.history.append(("prior", "turn"))
    call.conversation.task = asyncio.create_task(asyncio.sleep(30))
    if event == "mute":
        cam.muted = True
        room.handlers["track_muted"]()
    elif event == "camera":
        c = camera(sid="TR_Another")
        paired.track_publications = {c.sid: c}
        room.handlers["track_published"]()
    elif event == "unsubscribed":
        room.handlers["track_unsubscribed"](None, cam, paired)
    elif event == "extra":
        room.remote_participants["unexpected"] = peer(identity="unexpected", sid="PA_Another")
        room.handlers["participant_connected"]()
    elif event == "left":
        room.handlers["participant_disconnected"]()
    else:
        room.handlers["reconnecting"]()
    await call.close()
    assert call.ended.is_set() and call.ring is None
    assert call.conversation.task.cancelled() and not call.conversation.history
    room.local_participant.publish_data.assert_not_called()


async def test_stalled_camera_closes_without_rtc_track_event(tmp_path, monkeypatch):
    cam = camera()
    guest = peer(camera=cam)
    room = Room(guest=guest)
    call = ci.ScopedCall(room, ci.Settings.from_env(inputs(tmp_path)), AsyncMock())
    call.camera_stall_s = 0.01

    class Stream:
        aclose = AsyncMock()

        async def __aiter__(self):
            yield NS(frame=NS(width=160, height=120))
            await asyncio.Event().wait()

    stream = Stream()
    monkeypatch.setattr(rtc.VideoStream, "from_track", lambda **_: stream)
    assert call.activate()
    call.on_subscribed(NS(kind=rtc.TrackKind.KIND_VIDEO), cam, guest)
    await asyncio.wait_for(call.ended.wait(), 1)
    assert call.ring is None and not room.local_participant.publish_data.called
    await call.close()
    stream.aclose.assert_awaited_once()


@pytest.mark.parametrize("known", [True, False])
def test_launcher_redacts_exception_text(tmp_path, monkeypatch, caplog, known):
    env = inputs(tmp_path)
    for name, value in env.items():
        monkeypatch.setenv(name, value)
    monkeypatch.setattr(sys, "argv", ["vision_ci"])

    class PrivateClassName(RuntimeError):
        pass

    async def fail(settings):
        assert "LIVEKIT_TOKEN" not in os.environ
        raise (RuntimeError if known else PrivateClassName)(settings.token)

    monkeypatch.setattr(ci, "run_interruptible", fail)
    # main changes the process-wide umask; restore it after the isolated call.
    prior = os.umask(0o077)
    try:
        assert ci.main() == 1
    finally:
        os.umask(prior)
    assert ("type=RuntimeError" if known else "type=other") in caplog.text
    assert "PrivateClassName" not in caplog.text
    assert env["LIVEKIT_TOKEN"] not in caplog.text


async def test_model_exec_is_token_free_and_has_only_the_bound_fd(tmp_path, monkeypatch):
    for k, v in inputs(tmp_path).items():
        monkeypatch.setenv(k, v)
    started = AsyncMock(return_value=Child())
    monkeypatch.setattr(asyncio, "create_subprocess_exec", started)
    async with ci.model_diagnostics() as stderr:
        fd = stderr.fileno()
        _, url = await ci.start_model(tmp_path, "agent.vision_ci_model", stderr=fd)
    call = started.await_args
    assert url.startswith("http://127.0.0.1:")
    assert len(call.kwargs["pass_fds"]) == 1
    assert not (set(call.kwargs["env"]) & set(ci.REQUIRED))
    assert call.kwargs["env"]["HF_HUB_OFFLINE"] == "1"
    assert all(os.environ[k] not in call.args for k in ci.REQUIRED if k != "MODEL_DIR")
    assert call.kwargs["stdout"] == asyncio.subprocess.DEVNULL
    assert call.kwargs["stderr"] == fd
    assert fd not in call.kwargs["pass_fds"]


async def test_never_joins_before_health(tmp_path, monkeypatch):
    order = []
    child = Child()
    settings = ci.Settings.from_env(inputs(tmp_path))

    async def start(*_, **__):
        order.append("spawn")
        return child, "http://127.0.0.1:7771"

    async def ready(*_):
        order.append("warm")
        raise ci.Refused("fixture startup failure")

    async def stop(*_):
        order.append("reap")

    join = AsyncMock()
    monkeypatch.setattr(ci, "start_model", start)
    monkeypatch.setattr(ci, "wait_ready", ready)
    monkeypatch.setattr(ci, "join", join)
    monkeypatch.setattr(ci, "stop_model", stop)
    with pytest.raises(ci.Refused):
        await ci.run(settings)
    assert order == ["spawn", "warm", "reap"]
    join.assert_not_called()


@pytest.mark.parametrize("device", ["cuda:0", "cpu"])
def test_ci_model_loader_is_local_bf16_and_rejects_offload(tmp_path, monkeypatch, device):
    cuda = NS(
        is_available=lambda: True,
        device_count=lambda: 1,
        is_bf16_supported=Mock(return_value=True),
        synchronize=Mock(),
    )
    torch = NS(bfloat16="bf16", cuda=cuda, device=str, set_num_threads=Mock())
    processor = NS(image_processor=NS(max_soft_tokens=MAX_SOFT_TOKENS))
    model = NS(
        config=NS(model_type="gemma4", text_config=NS(max_position_embeddings=8192)),
        num_parameters=lambda: 31_000_000_000,
        get_input_embeddings=lambda: NS(weight=NS(dtype=torch.bfloat16)),
        parameters=lambda: iter([NS(device=device)]),
    )
    model.eval = lambda: model
    proc_load, model_load = Mock(return_value=processor), Mock(return_value=model)
    monkeypatch.setitem(sys.modules, "torch", torch)
    monkeypatch.setitem(
        sys.modules,
        "transformers",
        NS(
            AutoProcessor=NS(from_pretrained=proc_load),
            AutoModelForImageTextToText=NS(from_pretrained=model_load),
        ),
    )
    if device == "cpu":
        with pytest.raises(ValueError, match="placement"):
            Gemma(tmp_path, system_prompt=ci_model.PUBLIC_INSTRUCTION, local_safetensors_only=True)
    else:
        Gemma(tmp_path, system_prompt=ci_model.PUBLIC_INSTRUCTION, local_safetensors_only=True)
        cuda.synchronize.assert_called_once()
    cuda.is_bf16_supported.assert_called_once_with(including_emulation=False)
    proc_load.assert_called_once_with(tmp_path, local_files_only=True, trust_remote_code=False)
    model_load.assert_called_once_with(
        tmp_path,
        local_files_only=True,
        trust_remote_code=False,
        use_safetensors=True,
        dtype=torch.bfloat16,
        low_cpu_mem_usage=True,
        device_map={"": 0},
    )


async def test_stderr_drops_noisy_partial_oversize_and_duplicate_lines(caplog):
    caplog.set_level("INFO", logger=core.AGENT_NAME)

    class Reader:
        def __init__(self):
            runtime = b"VISION_MODEL_RUNTIME torch=2.14.0 cuda=13.0 capability=12.1"
            failure = b"VISION_MODEL_FAILURE reason=warmup exception=RuntimeError"
            self.chunks = iter(
                [
                    b"raw auth=SECRET /private/model\n" + b"x" * ci.DIAGNOSTIC_READ_BYTES,
                    runtime + b"\n" + b"prefix " + runtime + b"\n" + runtime + b" suffix\n",
                    runtime + b"\r\n" + runtime + b"\x1b[0m\n" + runtime[:16],
                    runtime[16:] + b"\n" + runtime + b"\n",
                    b"VISION_MODEL_FAILURE reason=SECRET exception=RuntimeError\n",
                    b"VISION_MODEL_FAILURE reason=warmup exception=PathIsSECRET\n",
                    b"VISION_MODEL_FAILURE reason=warmup exception=RuntimeError SECRET\n",
                    failure + b"\n" + failure + b"\n",
                    b"VISION_MODEL_FAILURE reason=oom exception=OutOfMemoryError",
                    b"",
                ]
            )

        async def read(self, limit):
            assert limit == ci.DIAGNOSTIC_READ_BYTES
            return next(self.chunks)

    await ci.drain_model_stderr(Reader())
    assert caplog.messages == [
        "model_runtime torch=2.14.0 cuda=13.0 capability=12.1",
        "model_startup_failed reason=warmup exception=RuntimeError",
    ]


async def test_stderr_eof_does_not_accept_unterminated_record(caplog):
    reader = asyncio.StreamReader()
    reader.feed_data(b"VISION_MODEL_FAILURE reason=oom exception=OutOfMemoryError")
    reader.feed_eof()
    await ci.drain_model_stderr(reader)
    assert not caplog.messages


async def test_stderr_eof_cannot_block_cleanup_and_cancellation(monkeypatch):
    monkeypatch.setattr(ci, "DIAGNOSTIC_FLUSH_S", 0.01)
    started, done = asyncio.Event(), asyncio.Event()
    original = ci.drain_model_stderr

    async def drain(reader):
        started.set()
        try:
            await original(reader)
        finally:
            done.set()

    monkeypatch.setattr(ci, "drain_model_stderr", drain)
    extra_writer = None

    async def run():
        nonlocal extra_writer
        async with ci.model_diagnostics() as writer:
            # Simulate a library keeping the child stderr descriptor open past
            # the launcher's cancellation and cleanup.
            extra_writer = os.dup(writer.fileno())
            await asyncio.Future()

    task = asyncio.create_task(run())
    try:
        await asyncio.wait_for(started.wait(), 1)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(task, 1)
        assert done.is_set()
        with pytest.raises(BrokenPipeError):
            os.write(extra_writer, b"ignored")
    finally:
        if extra_writer is not None:
            os.close(extra_writer)


@pytest.mark.parametrize(("remaining", "logged"), [(120.9, 120), (-0.1, 0)])
async def test_warmup_logs_floored_remaining_lifetime_without_extending_scope(
    tmp_path, monkeypatch, caplog, remaining, logged
):
    settings = ci.Settings.from_env(inputs(tmp_path))
    child = Child()
    url = "http://127.0.0.1:7771"
    monkeypatch.setattr(ci.time, "time", lambda: settings.expires_at - remaining)
    monkeypatch.setattr(ci, "start_model", AsyncMock(return_value=(child, url)))
    ready = AsyncMock()
    join = AsyncMock()
    stop = AsyncMock()
    monkeypatch.setattr(ci, "wait_ready", ready)
    monkeypatch.setattr(ci, "join", join)
    monkeypatch.setattr(ci, "stop_model", stop)
    caplog.set_level("INFO", logger=core.AGENT_NAME)

    await ci.run(settings)

    ready.assert_awaited_once()
    assert ready.await_args.args[-1] == settings.expires_at
    admitted, infer, model_child = join.await_args.args
    assert admitted is settings and model_child is child
    assert infer.__self__.timeout_s == 45
    assert ci.ScopedCall(Room(), settings, infer).conversation.inference_timeout_s == 45
    assert MAX_REPLY_TOKENS == 96
    assert caplog.messages == [f"model_warmup_complete token_remaining_s={logged}"]
    stop.assert_awaited_once_with(child)


def test_driver_library_import_error_has_fixed_code():
    assert ci_model.classify_failure(
        "runtime_import", ImportError("libcuda.so.1: /private/library"), None
    ) == ("cuda_arch_or_driver", "ImportError")


@pytest.mark.parametrize(
    ("condition", "reason", "exception"),
    [
        ("mount", "model_not_read_only", "none"),
        ("missing", "model_missing", "none"),
        ("missing_shard", "model_missing", "FileNotFoundError"),
        ("driver", "cuda_arch_or_driver", "RuntimeError"),
        ("arch_warmup", "cuda_arch_or_driver", "RuntimeError"),
        ("accelerator", "cuda_arch_or_driver", "AcceleratorError"),
        ("unknown_subclass", "cuda_arch_or_driver", "other"),
        ("oom", "oom", "OutOfMemoryError"),
        ("oom_runtime", "oom", "RuntimeError"),
        ("warmup", "warmup", "TimeoutError"),
        ("unknown", "warmup", "other"),
    ],
)
def test_model_start_emits_only_safe_runtime_and_classified_failure(
    tmp_path, monkeypatch, capsys, condition, reason, exception
):
    from agent import vision_model

    class AcceleratorError(RuntimeError):
        pass

    class CudaOOM(AcceleratorError):
        pass

    class UnexpectedSecret(RuntimeError):
        pass

    message = "/private/model token=SECRET chat=private"
    readonly = 0 if condition == "mount" else os.ST_RDONLY
    monkeypatch.setattr(ci_model.os, "statvfs", lambda _: NS(f_flag=readonly))
    if condition != "missing":
        (tmp_path / "config.json").touch()
    cap = Mock(return_value=(12, 1))
    if condition == "driver":
        cap.side_effect = RuntimeError(f"CUDA driver version is insufficient: {message}")
    cuda = NS(
        is_available=lambda: True,
        device_count=lambda: 1,
        get_device_capability=cap,
        get_device_name=lambda _: "NVIDIA GeForce RTX 5090",
        is_bf16_supported=lambda **_: True,
        OutOfMemoryError=CudaOOM,
    )
    torch = NS(
        __version__="2.14.0+private_suffix",
        version=NS(cuda="13.0"),
        cuda=cuda,
        AcceleratorError=AcceleratorError,
    )
    monkeypatch.setitem(sys.modules, "torch", torch)
    load = Mock()
    warmup = load.return_value.warmup
    monkeypatch.setattr(vision_model, "Gemma", load)
    if condition == "missing_shard":
        load.side_effect = FileNotFoundError(message)
    warmup.side_effect = {
        "arch_warmup": RuntimeError(f"CUDA error: no kernel image is available: {message}"),
        "accelerator": AcceleratorError(f"CUDA error: no kernel image is available: {message}"),
        "unknown_subclass": UnexpectedSecret(f"CUDA error: invalid device function: {message}"),
        "oom": CudaOOM(message),
        "oom_runtime": RuntimeError(f"CUDA out of memory: {message}"),
        "warmup": TimeoutError(message),
        "unknown": UnexpectedSecret(message),
    }.get(condition)

    assert ci_model.start(tmp_path, -1) == 1

    captured = capsys.readouterr()
    assert not captured.out
    lines = captured.err.splitlines()
    if condition in {"mount", "missing"}:
        assert len(lines) == 1
    else:
        capability = "unavailable" if condition == "driver" else "12.1"
        assert lines[:-1] == [
            f"VISION_MODEL_RUNTIME torch=2.14.0 cuda=13.0 capability={capability}"
        ]
    assert lines[-1] == f"VISION_MODEL_FAILURE reason={reason} exception={exception}"
    assert ci_model.FAILURE_LINE.fullmatch(lines[-1].encode("ascii"))
    if condition in {"mount", "missing", "driver"}:
        load.assert_not_called()
