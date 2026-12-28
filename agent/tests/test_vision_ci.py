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
from agent import vision_core as core
from agent.vision_ci_model import PUBLIC_INSTRUCTION
from agent.vision_model import MAX_SOFT_TOKENS, Gemma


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


def test_launcher_redacts_exception_text(tmp_path, monkeypatch, caplog):
    env = inputs(tmp_path)
    for name, value in env.items():
        monkeypatch.setenv(name, value)
    monkeypatch.setattr(sys, "argv", ["vision_ci"])

    async def fail(settings):
        assert "LIVEKIT_TOKEN" not in os.environ
        raise RuntimeError(settings.token)

    monkeypatch.setattr(ci, "run_interruptible", fail)
    # main changes the process-wide umask; restore it after the isolated call.
    prior = os.umask(0o077)
    try:
        assert ci.main() == 1
    finally:
        os.umask(prior)
    assert "type=RuntimeError" in caplog.text
    assert env["LIVEKIT_TOKEN"] not in caplog.text


async def test_model_exec_is_token_free_and_has_only_the_bound_fd(tmp_path, monkeypatch):
    for k, v in inputs(tmp_path).items():
        monkeypatch.setenv(k, v)
    started = AsyncMock(return_value=Child())
    monkeypatch.setattr(asyncio, "create_subprocess_exec", started)
    _, url = await ci.start_model(tmp_path, "agent.vision_ci_model")
    call = started.await_args
    assert url.startswith("http://127.0.0.1:")
    assert len(call.kwargs["pass_fds"]) == 1
    assert not (set(call.kwargs["env"]) & set(ci.REQUIRED))
    assert call.kwargs["env"]["HF_HUB_OFFLINE"] == "1"
    assert all(os.environ[k] not in call.args for k in ci.REQUIRED if k != "MODEL_DIR")
    assert call.kwargs["stdout"] == call.kwargs["stderr"] == asyncio.subprocess.DEVNULL


async def test_never_joins_before_health(tmp_path, monkeypatch):
    order = []
    child = Child()
    settings = ci.Settings.from_env(inputs(tmp_path))

    async def start(*_):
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
            Gemma(tmp_path, system_prompt=PUBLIC_INSTRUCTION, local_safetensors_only=True)
    else:
        Gemma(tmp_path, system_prompt=PUBLIC_INSTRUCTION, local_safetensors_only=True)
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
