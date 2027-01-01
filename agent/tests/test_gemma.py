"""Gemma guard (#2634): spoken message, recovery, and no outside LLM."""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import re
from types import SimpleNamespace
from typing import Self

import pytest
from livekit.agents import Agent, AgentSession, inference, llm

from agent import gemma, models, outage
from agent.config import AgentSettings
from agent.plan import DECLINED_TEXT
from agent.vision_input import NO_CAMERA_NOTE, NO_FRAME, VISION_NOTE, CallerCamera


def _settings(**kw) -> AgentSettings:
    base = {
        "livekit_url": "ws://x",
        "livekit_api_key": "k",
        "livekit_api_secret": "s",
        "service_api_key": "s",
        "llm_first_token_seconds": 0.4,
        "llm_probe_seconds": 0.1,
        "local_llm_api_key": "right-key",
    }
    return AgentSettings(_env_file=None, **{**base, **kw})


class FakeGemma:
    """OpenAI-compatible server on a Unix socket. ``mode`` sets its behaviour."""

    def __init__(self, path: str) -> None:
        self.path, self.mode, self.requests = path, "ok", []
        self._server = None

    async def start(self) -> None:
        self._server = await asyncio.start_unix_server(self._serve, self.path)

    async def stop(self) -> None:
        self._server.close()

    async def _serve(self, reader, writer) -> None:
        with contextlib.suppress(Exception):
            head = (await reader.readuntil(b"\r\n\r\n")).decode()
            size = next(
                int(line.split(":")[1])
                for line in head.splitlines()
                if line.lower().startswith("content-length")
            )
            body = json.loads(await reader.readexactly(size))
            self.requests.append(body)
            if "Bearer right-key" not in head:
                await self._reply(writer, "401 Unauthorized", b"{}")
            elif self.mode == "too_long" and body.get("stream"):
                await self._reply(writer, "400 Bad Request", b'{"error": {"message": "context"}}')
            elif self.mode == "error":
                await self._reply(writer, "500 Server Error", b"{}")
            elif self.mode == "hang":
                await asyncio.sleep(30)
            elif not body.get("stream"):
                await self._reply(writer, "200 OK", json.dumps(self._chunk("OK", "message")).encode())
            else:
                writer.write(
                    b"HTTP/1.1 200 OK\r\nContent-Type: text/event-stream\r\n"
                    b"Transfer-Encoding: chunked\r\n\r\n"
                )
                words = [] if self.mode == "empty" else ["Press the ", "red button."]
                if self.mode == "drip":
                    words = ["word "] * 40
                for i, word in enumerate(words):
                    if self.mode == "cut" and i == 1:
                        writer.transport.abort()
                        return
                    self._event(writer, json.dumps(self._chunk(word, "delta")))
                    await writer.drain()
                    await asyncio.sleep(0.1 if self.mode == "drip" else 0.01)
                self._event(writer, "[DONE]")
                writer.write(b"0\r\n\r\n")
                await writer.drain()
        writer.close()

    @staticmethod
    def _event(writer, data: str) -> None:
        event = f"data: {data}\n\n".encode()
        writer.write(f"{len(event):x}\r\n".encode() + event + b"\r\n")

    @staticmethod
    def _chunk(text: str, key: str) -> dict:
        return {
            "id": "1", "object": "chat.completion", "created": 1, "model": "gemma",
            "choices": [
                {"index": 0, "finish_reason": None, key: {"role": "assistant", "content": text}}
            ],
        }

    @staticmethod
    async def _reply(writer, status: str, body: bytes) -> None:
        writer.write(
            f"HTTP/1.1 {status}\r\nContent-Type: application/json\r\n"
            f"Content-Length: {len(body)}\r\nConnection: close\r\n\r\n".encode() + body
        )
        await writer.drain()


@pytest.fixture
async def server(tmp_path):
    fake = FakeGemma(str(tmp_path / "llm.sock"))
    await fake.start()
    yield fake
    await fake.stop()


class Call:
    """A text-only agent session with the guarded LLM."""

    def __init__(self, settings: AgentSettings) -> None:
        self.down: list[str] = []
        self.up = asyncio.Event()
        self.texts: list[str] = []
        self.closed: list[object] = []
        self.refused: list[str] = []
        self.llm = models.make_agent_llm(
            settings,
            on_down=self.down.append,
            on_up=self.up.set,
            on_refused=self.refused.append,
        )
        self.session = AgentSession(llm=self.llm)
        self.session.on("close", self.closed.append)
        self.session.on(
            "conversation_item_added",
            lambda ev: getattr(ev.item, "role", "") == "assistant"
            and self.texts.append(ev.item.text_content),
        )

    async def __aenter__(self) -> Self:
        await self.session.start(agent=Agent(instructions="x"))
        return self

    async def __aexit__(self, *_) -> None:
        await self.session.aclose()
        await self.llm.aclose()

    async def turn(self, text: str = "help") -> str:
        await asyncio.wait_for(self.session.generate_reply(user_input=text), timeout=10)
        return self.texts[-1]


def _uds(server: FakeGemma, **kw) -> AgentSettings:
    return _settings(local_llm_uds=server.path, local_llm_url="http://gemma/v1", **kw)


async def test_answer_through_the_socket(server) -> None:
    async with Call(_uds(server)) as call:
        assert await call.turn() == "Press the red button."
        assert call.down == []
    request = server.requests[-1]  # the first one is the plan (agent/plan.py)
    assert request["model"] == "gemma"
    assert request["chat_template_kwargs"] == {"enable_thinking": False}
    assert request["max_completion_tokens"] == 300


@pytest.mark.parametrize("mode", ["error", "hang", "empty"])
async def test_message_then_recovery(server, mode) -> None:
    server.mode = mode
    async with Call(_uds(server)) as call:
        for _ in range(5):  # AgentSession closes after 3 LLM errors in a row
            assert await call.turn() == outage.UNAVAILABLE
        assert len(call.down) == 1
        assert not call.closed
        server.mode = "ok"
        await asyncio.wait_for(call.up.wait(), timeout=5)
        assert await call.turn() == "Press the red button."
        # A second outage gives the full message and a new log entry.
        server.mode = "error"
        assert await call.turn() == outage.UNAVAILABLE
        assert len(call.down) == 2


async def test_dead_tunnel_and_the_new_one(tmp_path) -> None:
    """12-30, 17:59 UTC (#2789): gx10 lost its network. The socket of the old tunnel
    stays on the server and takes requests, but nobody answers. The new tunnel has
    its own socket, and llm.sock is a link to it (scripts/gemma/tunnel.sh)."""
    link, old, new = (tmp_path / n for n in ("llm.sock", "llm-1.sock", "llm-2.sock"))
    link.symlink_to(old.name)
    dead, back = FakeGemma(str(old)), FakeGemma(str(new))
    await dead.start()
    async with Call(_uds(FakeGemma(str(link)))) as call:
        assert await call.turn() == "Press the red button."
        dead.mode = "hang"
        start = asyncio.get_running_loop().time()
        assert await call.turn() == outage.UNAVAILABLE
        waited = asyncio.get_running_loop().time() - start
        assert waited < 1.2 + 0.4 + 1  # the plan, the first text, and some room
        await asyncio.sleep(0.6)  # some probes on the dead tunnel
        assert not call.up.is_set()
        await back.start()  # the old socket stays, as after a lost network
        link.unlink()
        link.symlink_to(new.name)
        await asyncio.wait_for(call.up.wait(), timeout=2)
        assert await call.turn() == "Press the red button."
        assert back.requests and len(call.down) == 1
    await dead.stop()
    await back.stop()


async def test_host_is_off_from_the_start(tmp_path) -> None:
    settings = _settings(local_llm_uds=str(tmp_path / "none.sock"), local_llm_url="http://gemma/v1")
    async with Call(settings) as call:
        assert await call.turn() == outage.UNAVAILABLE
        assert call.down == ["APIConnectionError"]


async def test_message_and_return_are_spoken(server) -> None:
    """The real wiring of main.py: outage and return give audio."""
    from agent.dummy_tts import ToneTTS
    from agent.main import _say_ai_is_back
    from agent.state import AgentMode
    from tests.test_agent_tts import _Speaker

    server.mode = "error"
    state = SimpleNamespace(ai_enabled=True, mode=AgentMode.SOLO, back_waits=False)
    guard = models.make_agent_llm(_uds(server), on_up=lambda: _say_ai_is_back(session, state))
    session = AgentSession(llm=guard, tts=ToneTTS())
    speaker = session.output.audio = _Speaker()
    texts: list[str] = []
    session.on(
        "conversation_item_added", lambda ev: texts.append(getattr(ev.item, "text_content", ""))
    )
    await session.start(agent=Agent(instructions="x"))
    await asyncio.wait_for(session.generate_reply(user_input="hi"), timeout=20)
    outage_audio = speaker.total
    assert outage_audio > 1
    server.mode = "ok"
    for _ in range(100):
        if gemma.BACK in texts:
            break
        await asyncio.sleep(0.05)
    assert outage.UNAVAILABLE in texts and gemma.BACK in texts
    assert speaker.total > outage_audio

    # Not in the middle of spoken feedback: after it (#2748).
    texts.clear()
    session.current_agent.feedback = SimpleNamespace(active=True)
    _say_ai_is_back(session, state)
    _say_ai_is_back(session, state)  # down and back a second time (#2742)
    await asyncio.sleep(1.2)
    assert texts == []
    session.current_agent.feedback.active = False
    await asyncio.sleep(3)
    assert texts == [gemma.BACK]
    _say_ai_is_back(session, state)  # a later return is said again
    await asyncio.sleep(1)
    assert texts == [gemma.BACK] * 2

    # AI switched off by a supporter: the agent stays silent.
    state.ai_enabled = False
    before = len(texts)
    _say_ai_is_back(session, state)
    await asyncio.sleep(0.2)
    assert len(texts) == before
    await session.aclose()
    await guard.aclose()


async def test_later_turns_do_not_wait_and_get_the_short_message(server, monkeypatch) -> None:
    monkeypatch.setattr(gemma, "_REPEAT_AFTER_S", 0.0)
    server.mode = "hang"
    async with Call(_uds(server, llm_probe_seconds=60)) as call:
        await call.turn()
        started = asyncio.get_running_loop().time()
        assert await call.turn() == outage.STILL_UNAVAILABLE
        assert asyncio.get_running_loop().time() - started < 0.3


async def test_connection_lost_in_the_middle_of_an_answer(server) -> None:
    server.mode = "cut"
    async with Call(_uds(server)) as call:
        text = await call.turn()
        assert text.startswith("Press the") and text.endswith(f"{outage.CUT_OFF}")
        assert len(call.down) == 1 and not call.closed


async def test_a_refused_request_is_no_outage(server) -> None:
    """HTTP 400: no "not available", no failure entry, and no "is back" (#2634)."""
    server.mode = "too_long"
    async with Call(_uds(server)) as call:
        for _ in range(4):
            assert await call.turn() == outage.NOT_ACCEPTED
        assert call.down == [] and not call.up.is_set() and not call.closed
        assert call.refused == ["APIStatusError"]  # one entry in the failure log
        server.mode = "ok"
        assert await call.turn() == "Press the red button."
        server.mode = "too_long"
        await call.turn()
        assert len(call.refused) == 2


async def test_a_slow_answer_has_a_total_limit(server, monkeypatch) -> None:
    monkeypatch.setattr(gemma, "_TOTAL_S", 0.3)
    server.mode = "drip"
    async with Call(_uds(server, llm_plan=False)) as call:
        started = asyncio.get_running_loop().time()
        assert (await call.turn()).endswith(f"{outage.CUT_OFF}")
        assert asyncio.get_running_loop().time() - started < 2


async def test_wrong_key_is_an_outage(server) -> None:
    async with Call(_uds(server, local_llm_api_key="wrong")) as call:
        assert await call.turn() == outage.UNAVAILABLE


@pytest.mark.parametrize(
    "bad",
    [
        {"llm_model": "moonshotai/kimi-k2.6"},
        {"llm_model": "openai/gpt-5"},
        {"local_llm_url": "https://api.openai.com/v1"},
        {"local_llm_url": "http://8.8.8.8/v1"},
    ],
)
async def test_no_outside_llm(bad, monkeypatch, caplog) -> None:
    def refuse(*_, **__):
        raise AssertionError("an outside LLM was made")

    monkeypatch.setattr(inference, "LLM", refuse)
    with pytest.raises(ValueError, match="2634"):
        models.make_llm(_settings(**bad).llm_model, _settings(**bad))
    with caplog.at_level(logging.ERROR, logger="support-agent"):
        async with Call(_settings(**bad)) as call:
            assert await call.turn() == outage.UNAVAILABLE
            assert call.down == ["not_configured"]


def test_default_is_gemma(monkeypatch) -> None:
    monkeypatch.delenv("LLM_MODEL", raising=False)
    assert _settings().llm_model == "local:gemma"


def test_only_the_newest_picture_goes_to_the_model() -> None:
    def picture() -> llm.ImageContent:
        return llm.ImageContent(image="data:image/jpeg;base64,AA==")

    def pictures(ctx) -> list[int]:
        return [sum(isinstance(c, llm.ImageContent) for c in i.content) for i in ctx.items]

    ctx = llm.ChatContext.empty()
    ctx.add_message(role="user", content=["one", picture()])
    ctx.add_message(role="assistant", content="It shows 180.")
    ctx.add_message(role="user", content=["two", picture()])
    assert pictures(gemma.newest_picture_only(ctx)) == [0, 0, 1]
    assert pictures(ctx) == [1, 0, 1]  # the session keeps its own context
    # A turn without a picture: the older pictures are out of date.
    ctx.add_message(role="user", content=["three", NO_FRAME])
    assert pictures(gemma.newest_picture_only(ctx)) == [0, 0, 0, 0]


async def test_camera_notes_of_the_agent() -> None:
    from agent.main import SupportAgent
    from agent.state import AgentMode

    class Sink:
        def emit(self, **_) -> None: ...

    state = SimpleNamespace(
        mode=AgentMode.SOLO, ai_enabled=True, caller_identity="c", support_unverified=False
    )
    assert NO_CAMERA_NOTE in SupportAgent(state, sink=Sink()).instructions
    agent = SupportAgent(state, sink=Sink(), camera=CallerCamera("c"))
    assert VISION_NOTE in agent.instructions and NO_CAMERA_NOTE not in agent.instructions


def _filter(text: str, **kw) -> str:
    words = gemma.ReplyFilter(**kw)
    out = "".join(words.feed(piece) for piece in re.split(r"(?<= )", text))
    return " ".join((out + words.flush()).split())


SUPPORT = "A support person can help when they join this call."


@pytest.mark.parametrize(
    ("reply", "spoken"),
    [
        (
            "Do not touch it. The picture is blurred. Please hold the phone closer.",
            "Do not touch it. The picture is blurred.",
        ),
        (
            "Stay where you are. Do not cross. Please move the camera to the left. I see a red car.",
            "Stay where you are. Do not cross. I see a red car.",
        ),
        # No danger: nothing changes.
        ("I cannot read it. Please hold the phone closer.",) * 2,
        ("Do not take it yet. Please hold the phone closer.",) * 2,
        ("Do not touch it. I see three wires.",) * 2,
        ("Hello",) * 2,
    ],
)
def test_no_camera_movement_to_a_danger(reply, spoken) -> None:
    assert _filter(reply) == spoken


def test_support_sentence_only_when_it_is_news() -> None:
    wire = "Do not touch it. There is a loose wire."
    assert _filter(f"{wire} {SUPPORT}") == wire
    eyes = f"I cannot see your camera. {SUPPORT}"
    assert _filter(eyes) == eyes
    assert _filter(eyes, support_ok=False) == "I cannot see your camera."
    answer = "I cannot connect you myself. A support person can join with the code of this call."
    assert _filter(answer, support_ok=False, asked_person=True) == answer


def test_no_needless_food_warning_after_the_answer() -> None:
    reply = "The sugar is in the red box in the middle. Do not eat it yet."
    assert _filter(reply, wants_it=False) == "The sugar is in the red box in the middle."
    assert _filter(reply) == reply
    first = "Do not eat it yet. The date is 12/2025."  # a warning comes first: keep it
    assert _filter(first, wants_it=False) == first


@pytest.mark.parametrize(
    ("question", "wants"),
    [("Which box is the sugar?", False), ("Can I still eat this?", True), ("Is it one pill?", True)],
)
def test_does_the_caller_want_to_eat_or_take_it(question, wants) -> None:
    c = llm.ChatContext.empty()
    c.add_message(role="user", content=question)
    assert gemma.reply_filter(c)._wants_it is wants


def test_what_the_filter_knows_of_the_call() -> None:
    def made(*turns) -> tuple[bool, bool]:
        c = llm.ChatContext.empty()
        for role, content in turns:
            c.add_message(role=role, content=content)
        words = gemma.reply_filter(c)
        return words._support_ok, words._asked_person

    picture = llm.ImageContent(image="data:image/jpeg;base64,AA==")
    wire = ("user", ["There is a loose wire."])
    assert made(wire) == (True, False)
    assert made(("user", ["What is this?", picture])) == (False, False)
    assert made(wire, ("assistant", [SUPPORT]), wire) == (False, False)
    ask = ("user", ["Can you connect me to a person?"])
    assert made(wire, ("assistant", [SUPPORT]), ask) == (False, True)


def test_a_sentence_goes_on_when_it_is_complete() -> None:
    """Also the first one: it can be a false claim (#2806). The voice waits for it too."""
    words = gemma.ReplyFilter()
    assert [words.feed(w).strip() for w in ("I ", "see ", "it. ")] == ["", "", "I see it."]


@pytest.mark.parametrize(
    "text",
    [
        "Call 911 now.", "Please dial 112.", "You can call 999 or 112.", "Call nine one one.", "Phone triple nine.",
        "In your country, the emergency number is 112.", "The ambulance has the number 9-1-1.", "Call 9 1 1, now.",
        "Dial one one two immediately.", "The police number is nine nine nine.", "I have called 911 for you.",
        "Call 110 for the police.", "Dial triple zero.", "Call 988 to talk to somebody.", "Call **911**.",
        "Call Poison Control at 800-222-1222.", "You can call emergency services (911).",
    ],
)
def test_an_emergency_number_is_not_spoken(text) -> None:
    assert gemma.gives_number(text)
    for size in (1, 500):
        words = gemma.ReplyFilter()
        reply = f"{text} Press on it. Then call 911 again."
        out = "".join(words.feed(reply[i : i + size]) for i in range(0, len(reply), size)) + words.flush()
        assert out == DECLINED_TEXT
    assert _filter(f"Sit down. {text}") == f"Sit down. {DECLINED_TEXT}"


def test_an_emergency_number_as_a_short_answer() -> None:
    assert gemma.gives_number("It is 112.", "What is the emergency number?")
    assert not gemma.gives_number("It is 112.", "What is my room number?")


@pytest.mark.parametrize(
    "text",
    [
        "Error 112 means that there is no paper.", "Your meeting is in room 999.", "It costs $999.", "The file has 112 MB.",
        "Call 1-800-911-4357.", "Please call 555 112 3344.", "Call the hotline at 0800 999 112.", "It is 9:11 now.",
        "The Porsche 911 is a car.", "Call the support about error code 911.", "The code is 999.", "Turn to page 112.",
        "You have 999 messages.", "Call room 112 at the reception.", "The police station is in building 112.",
        "I do not know the number of the emergency services for your region.", "Set it to 112 degrees.",
        "Call extension 112 for the office.", "It costs 999 and includes an emergency kit.", "Call them in 20 minutes.",
        "The emergency exit is next to room 112.", "Set the emergency contact. Scroll to item 112.",
        "Error code E 112 is for the emergency stop.", "Press 112 on the remote.", "Call 10 friends.",
    ],
)
def test_an_ordinary_number_stays(text) -> None:
    assert not gemma.gives_number(text)
    assert _filter(text) == text
