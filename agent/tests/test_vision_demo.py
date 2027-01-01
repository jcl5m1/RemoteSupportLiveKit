"""Offline tests for the typed vision demo (no RTC service or model weights)."""

import asyncio
import json
import logging
import threading
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
from livekit import api, rtc

from agent import vision_core as core
from agent.vision_agent import (
    AliasPairingRefused,
    guest_join,
    keyed_join,
    pairing_selector,
    private_settings,
    select_alias_tester,
)
from agent.vision_model import MAX_REPLY_TOKENS, bounded_answer, create_app, messages, valid_request
from agent.vision_pair import PairedCall
from agent.vision_pair import Tester as PairTester


def ring_at(now):
    ring = core.FrameRing()
    for i in core.OFFSETS:
        ring.append(now + i - 0.1, f"on-time-{i}")
        ring.append(now + i + 0.2, f"later-{i}")
    return ring


def test_frame_ring_is_causal_ordered_and_bounded():
    ring = ring_at(20.0)
    assert ring.capture(20.0) == tuple(f"on-time-{i}" for i in core.OFFSETS)
    assert ring.capture(20.6) == tuple(f"later-{i}" for i in core.OFFSETS)
    assert ring.capture(19.0) is None
    ring.append(28.0, "new")
    assert ring.capture(20.0) is None
    for i in range(100):
        ring.append(29.0 + i * 0.25, "long-running")
    assert len(ring.frames) <= 40


@pytest.mark.parametrize(
    "value",
    [
        b"broken",
        b"[]",
        b'{"text":33}',
        b'{"text":"\\ud800"}',
        b'{"text":"/command"}',
        b'{"text":"url","show":{}}',
        b'{"text":"photo","photo":{}}',
    ],
)
def test_nonquestion_chat_is_ignored(value):
    assert core.chat_question(value) is None


def test_web_question_shape():
    assert (
        core.chat_question(b'{"text":"  What is this?  ","name":"User","ts":0}') == "What is this?"
    )
    assert core.chat_question(json.dumps({"text": "a" * 501}).encode()) is None
    assert core.chat_question(b"[" * 5000) is None


@pytest.mark.asyncio
async def test_history_serialization_and_single_active_question(caplog):
    caplog.set_level(logging.INFO)
    published, requests = [], []
    release = asyncio.Event()

    async def infer(history, question, frames):
        requests.append((history, question, frames))
        await release.wait()
        return core.Answer("A red triangle.", 0.1, 0.2)

    async def publish(text):
        published.append(text)

    chat = core.Conversation(infer, publish, inference_timeout_s=1.0)
    arrived = time.monotonic() - 5.01
    assert chat.start("test-private question", arrived, ring_at(arrived))
    assert not chat.start("not queued", arrived, ring_at(arrived))
    release.set()
    await chat.task
    assert len(published[0]) <= core.MAX_ANSWER_CHARS
    assert chat.start("follow up", arrived, ring_at(arrived))
    await chat.task
    assert requests[1][:2] == ((("test-private question", published[0]),), "follow up")
    assert "test-private" not in caplog.text and published[0] not in caplog.text
    assert "wait_s=" in caplog.text and "generate_s=0.200" in caplog.text
    await chat.close()
    assert not chat.history


@pytest.mark.asyncio
async def test_missing_frames_and_timeout_fallback_do_not_enter_history(caplog):
    caplog.set_level(logging.INFO)
    published, calls = [], []

    async def infer(*_):
        calls.append(1)
        await asyncio.sleep(5)

    async def publish(text):
        published.append(text)

    chat = core.Conversation(infer, publish, inference_timeout_s=0.01)
    arrived = time.monotonic() - 5.01
    for ring in (None, ring_at(arrived)):
        assert chat.start("question", arrived, ring)
        await asyncio.wait_for(chat.task, 1)
    assert calls == [1]
    assert published == [core.FALLBACK, core.FALLBACK]
    assert "status=timeout" in caplog.text
    assert "status=no_frames" in caplog.text
    assert not chat.history


def test_prompt_preserves_system_prior_turn_and_six_explicit_frames():
    prompt = messages("configured prompt", [["earlier", "answer"]], "follow-up")
    assert [msg["role"] for msg in prompt] == ["system", "user", "assistant", "user"]
    assert prompt[0]["content"][0]["text"] == "configured prompt"
    parts = prompt[-1]["content"]
    assert core.OFFSETS == (0, 1, 2, 3, 4, 5)
    assert "when the chat message arrived" in core.HEADER
    assert core.LABELS[0] == "Camera sample at chat arrival (0 s):"
    assert core.LABELS[-1] == "Camera sample 5 s after chat arrival:"
    assert parts[0]["text"] == f"{core.HEADER}\n{core.LABELS[0]}\n"
    assert [
        parts[i - 1]["text"].strip().splitlines()[-1]
        for i, p in enumerate(parts)
        if p["type"] == "image"
    ] == list(core.LABELS)
    assert parts[-1]["text"] == "\nfollow-up"


def model_request():
    return {"question": "synthetic question", "history": [], "frames": ["abc"] * 6, "timeout_s": 1}


def test_model_request_dimensions_are_bounded():
    data = model_request()
    assert valid_request(data)
    assert not valid_request(data | {"frames": ["abc"] * 5})
    assert not valid_request(data | {"timeout_s": float("nan")})
    assert not valid_request(data | {"history": [["", "sensitive"]]})


@pytest.mark.asyncio
async def test_model_http_serializes_real_work_and_sanitizes_errors():
    class BlockingModel:
        started = threading.Event()
        finish = threading.Event()

        def answer(self, data, deadline):
            self.started.set()
            assert self.finish.wait(3)
            if data["question"] == "timeout":
                raise TimeoutError("don't log me")
            raise ValueError("don't log me")

    model = BlockingModel()
    transport = httpx.ASGITransport(app=create_app(model))
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        assert (await client.get("/health")).json() == {"ready": True}
        first = asyncio.create_task(client.post("/answer", json=model_request()))
        try:
            assert await asyncio.to_thread(model.started.wait, 1)
            second = await client.post("/answer", json=model_request())
            assert second.status_code == 503
        finally:
            model.finish.set()
            response = await first
        assert response.status_code == 422
        assert response.json() == {"error": "inference_failed"}
        timeout = await client.post("/answer", json=model_request() | {"question": "timeout"})
        assert timeout.status_code == 504
        assert timeout.json() == {"error": "timeout"}
        assert (await client.post("/answer", content=b'{"question": "do not echo"}')).json() == {
            "error": "invalid_request"
        }


@pytest.mark.asyncio
async def test_guest_rejects_a_nonlocal_response_or_unexpected_room():
    async def handler(request):
        assert request.url.path == "/v1/calls/synthetic/join"
        return httpx.Response(
            200,
            json={
                "livekit": {
                    "token": "test-only",
                    "room_name": "call_synthetic",
                    "ws_url": "wss://example.invalid",
                }
            },
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        with pytest.raises(ValueError, match="127.0.0.1"):
            await guest_join(client, "http://127.0.0.1:1", "synthetic")


async def test_keyed_file_privacy_and_scope(tmp_path: Path):
    file = tmp_path / "local-only.env"
    file.write_text(
        "LIVEKIT_URL=ws://127.0.0.1:7880\nLIVEKIT_API_KEY=synthetic\n"
        "LIVEKIT_API_SECRET=synthetic-only-not-a-real-secret-0000\nLIVEKIT_ROOM=call_demo\n"
        "LIVEKIT_TESTER_IDENTITY=guest-tester-1234abcd\nLIVEKIT_TESTER_SID=PA_LocalTester\n"
    )
    file.chmod(0o644)
    with pytest.raises(ValueError, match="owner-only"):
        private_settings(file)
    file.chmod(0o600)
    settings = private_settings(file)
    (url, token), selected = await keyed_join(settings, allow_hosted=False)
    assert url == "ws://127.0.0.1:7880"
    assert selected == PairTester("guest-tester-1234abcd", "PA_LocalTester")
    claim = api.TokenVerifier(settings["LIVEKIT_API_KEY"], settings["LIVEKIT_API_SECRET"]).verify(
        token
    )
    assert claim.identity == core.AGENT_NAME and claim.identity.startswith("agent")
    assert claim.video.room == "call_demo"
    assert claim.video.room_join and claim.video.can_subscribe and claim.video.can_publish_data
    assert not claim.video.can_publish
    with pytest.raises(ValueError, match="hosted signaling"):
        await keyed_join(settings | {"LIVEKIT_URL": "wss://example.invalid"}, allow_hosted=False)
    with pytest.raises(ValueError, match="explicit call_"):
        await keyed_join(settings | {"LIVEKIT_ROOM": "rs_protected"}, allow_hosted=False)
    alias = tmp_path / "alias"
    alias.symlink_to(file)
    with pytest.raises(OSError):
        private_settings(alias)
    with pytest.raises(ValueError, match="participant SID"):
        await keyed_join(settings | {"LIVEKIT_TESTER_SID": "not-a-sid"}, allow_hosted=False)


def alias_guest(**overrides):
    fields = {
        "identity": "guest-fixture-1234abcd",
        "sid": "PA_Fixture",
        "name": "vision-0000000000",
        "kind": api.ParticipantInfo.Kind.STANDARD,
        "state": api.ParticipantInfo.State.ACTIVE,
    }
    return api.ParticipantInfo(**(fields | overrides))


def test_alias_lookup_pins_current_identity_and_sid():
    chosen = select_alias_tester("vision-0000000000", [alias_guest()])
    assert chosen == PairTester("guest-fixture-1234abcd", "PA_Fixture")


@pytest.mark.parametrize(
    "participants",
    [
        [],
        [alias_guest(name="vision-1111111111")],
        [alias_guest(name="Vision-0000000000")],
        [alias_guest(name="vision-0000000000 ")],
        [alias_guest(identity="agent-fixture")],
        [alias_guest(state=api.ParticipantInfo.State.JOINING)],
        [alias_guest(kind=api.ParticipantInfo.Kind.AGENT)],
        [alias_guest(), alias_guest(identity="guest-other-1234abcd", sid="PA_Other")],
        [alias_guest(), alias_guest(identity="agent-fixture", sid="PA_Other", name="other")],
    ],
)
def test_alias_lookup_refuses_wrong_mismatched_or_multiple_participants(participants):
    with pytest.raises(AliasPairingRefused):
        select_alias_tester("vision-0000000000", participants)


def test_alias_and_manual_pairing_are_exclusive():
    manual = {
        "LIVEKIT_TESTER_IDENTITY": "guest-fixture-1234abcd",
        "LIVEKIT_TESTER_SID": "PA_Fixture",
    }
    alias = {"LIVEKIT_TESTER_ALIAS": "vision-0000000000"}
    assert pairing_selector(alias) == alias["LIVEKIT_TESTER_ALIAS"]
    with pytest.raises(ValueError, match="either"):
        pairing_selector(manual | alias)
    with pytest.raises(ValueError, match="either"):
        pairing_selector({"LIVEKIT_TESTER_IDENTITY": manual["LIVEKIT_TESTER_IDENTITY"]})
    with pytest.raises(AliasPairingRefused):
        pairing_selector({"LIVEKIT_TESTER_ALIAS": "not a valid alias"})


@pytest.mark.parametrize(
    "result",
    [
        core.Answer("partial response", 0.1, 0.2, truncated=True),
        core.Answer("x" * (core.MAX_ANSWER_CHARS + 1), 0.1, 0.2),
    ],
)
async def test_truncated_response_gets_fallback_without_history(result):
    publish = AsyncMock()
    chat = core.Conversation(AsyncMock(return_value=result), publish, inference_timeout_s=1.0)
    arrived = time.monotonic() - 5.01
    assert chat.start("question", arrived, ring_at(arrived))
    await asyncio.wait_for(chat.task, 1)
    publish.assert_awaited_once_with(core.FALLBACK)
    assert not chat.history


@pytest.mark.parametrize(
    ("text", "n_tokens"),
    [("x" * (core.MAX_ANSWER_CHARS + 1), 10), ("partial", MAX_REPLY_TOKENS)],
)
async def test_model_caps_report_no_partial_text(text, n_tokens):
    result = bounded_answer(text, n_tokens, 0.2, 0.3)
    assert result.truncated and result.text == ""
    transport = httpx.ASGITransport(app=create_app(SimpleNamespace(answer=lambda *_: result)))
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        response = await client.post("/answer", json=model_request())
    assert response.status_code == 200
    assert response.json() == {"text": "", "read_s": 0.2, "generate_s": 0.3, "truncated": True}


def paired_call(infer):
    tester = PairTester("guest-tester-1234abcd", "PA_Paired")
    camera = SimpleNamespace(
        source=rtc.TrackSource.SOURCE_CAMERA, muted=False, subscribed=True, track=object()
    )
    participant = SimpleNamespace(
        identity=tester.identity, sid=tester.sid, track_publications={"TR_Pinned": camera}
    )
    callbacks = {}
    room = SimpleNamespace(
        remote_participants={tester.identity: participant},
        local_participant=SimpleNamespace(publish_data=AsyncMock()),
        on=callbacks.__setitem__,
    )
    pair = PairedCall(room, tester, infer, inference_timeout_s=1.0)
    pair.attach()
    pair.selected = camera
    pair.track = camera.track
    pair.refresh()
    arrived = time.monotonic() - 5.01
    pair.ring = ring_at(arrived)
    return pair, participant, camera, callbacks, arrived


async def test_wrong_sender_is_ignored_and_reply_is_directed_only_to_the_pinned_tester():
    infer = AsyncMock(return_value=core.Answer("A red triangle.", 0.1, 0.2))
    pair, tester, _, callbacks, arrived = paired_call(infer)
    publish = pair.room.local_participant.publish_data
    for sender in (
        None,
        SimpleNamespace(identity="guest-other-1234abcd", sid="PA_Other"),
        SimpleNamespace(identity=tester.identity, sid="PA_New"),
    ):
        callbacks["data_received"](
            SimpleNamespace(topic="chat", participant=sender, data=b'{"text":"wrong sender"}')
        )
    assert pair.conversation.task is None
    infer.assert_not_called()
    assert pair.conversation.start("first", arrived, pair.ring)
    await asyncio.wait_for(pair.conversation.task, 1)
    assert json.loads(publish.await_args.args[0])["text"] == "A red triangle."
    assert publish.await_args.kwargs == {
        "destination_identities": [tester.identity],
        "reliable": True,
        "topic": "chat",
    }
    await pair.close()


@pytest.mark.parametrize(
    "change", ["leave", "new_sid", "second_participant", "camera", "reconnect", "no_event"]
)
async def test_late_inference_cannot_publish_across_pair_changes(change):
    started = asyncio.Event()
    cancelled = asyncio.Event()
    release = asyncio.Event()

    async def infer(history, question, frames):
        if question == "first":
            return core.Answer("initial reply", 0.1, 0.2)
        assert history == (("first", "initial reply"),)
        started.set()
        try:
            await release.wait()
        except asyncio.CancelledError:
            # Simulate a transport that returns a late response despite cancellation.
            cancelled.set()
            await release.wait()
        return core.Answer("must never escape", 0.1, 0.2)

    pair, tester, camera, callbacks, arrived = paired_call(infer)
    publish = pair.room.local_participant.publish_data
    assert pair.conversation.start("first", arrived, pair.ring)
    await asyncio.wait_for(pair.conversation.task, 1)
    assert pair.conversation.start("follow-up", arrived, pair.ring)
    try:
        await asyncio.wait_for(started.wait(), 1)
        if change == "leave":
            pair.room.remote_participants.clear()
            callbacks["participant_disconnected"](tester)
        elif change == "new_sid":
            pair.room.remote_participants[tester.identity] = SimpleNamespace(
                identity=tester.identity,
                sid="PA_Rejoined",
                track_publications={"TR_Pinned": camera},
            )
            callbacks["participant_connected"](pair.room.remote_participants[tester.identity])
        elif change == "second_participant":
            other = SimpleNamespace(identity="guest-other-1234abcd", sid="PA_Other")
            pair.room.remote_participants[other.identity] = other
            callbacks["participant_connected"](other)
        elif change in {"camera", "no_event"}:
            tester.track_publications = {"TR_Replaced": SimpleNamespace(**vars(camera))}
            if change == "camera":
                callbacks["track_unpublished"](camera, tester)
        elif change == "reconnect":
            callbacks["reconnecting"]()
        if change != "no_event":
            assert pair.ended.is_set() and not pair.conversation.history and pair.ring is None
            await asyncio.wait_for(cancelled.wait(), 1)
    finally:
        release.set()
        await asyncio.wait_for(pair.conversation.task, 1)
    publish.assert_awaited_once()  # Only the first reply, never the late one.
    assert pair.ended.is_set() and not pair.conversation.history
    assert not pair.conversation.start("new message", arrived, None)
    await pair.close()


@pytest.mark.parametrize("ready", [False, True])
async def test_bounded_pairing_and_room_lifetime(ready, caplog):
    caplog.set_level(logging.INFO)
    pair, *_ = paired_call(AsyncMock())
    if ready:
        pair.ready_or_ended.set()
    await asyncio.wait_for(pair.wait(setup_s=0.01, room_s=0.03), 1)
    assert pair.ended.is_set()
    assert ("room_time_limit" if ready else "pairing_timeout") in caplog.text
