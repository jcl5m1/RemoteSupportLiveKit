"""Spoken feedback (#2617): matching, the dialog, and the save."""

from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace

import httpx
import pytest
from livekit import agents
from livekit.agents import llm

from agent import feedback as fb
from agent.feedback import FeedbackFlow, FeedbackStore, Match, Phase, match_feedback
from agent.main import SupportAgent
from agent.state import AgentMode, SessionState

YES, MAYBE, NO = Match.YES, Match.MAYBE, Match.NO


@pytest.mark.parametrize(
    "text,match,words",
    [
        ("Feedback.", YES, ""),
        ("feedback", YES, ""),
        ("Feed back", YES, ""),
        ("Feedback, feedback!", YES, ""),
        ("Okay, feedback please.", YES, ""),
        ("Hey assistant, feedback.", YES, ""),
        ("I want to give feedback.", YES, ""),
        ("I'd like to leave some feedback please", YES, ""),
        ("I have some feedback.", YES, ""),
        ("I have feedback for you.", MAYBE, ""),
        ("Can I leave feedback?", YES, ""),
        ("Leave feedback", YES, ""),
        # The comment in the same turn.
        ("Feedback, the answer was too slow.", YES, "the answer was too slow."),
        ("Feedback: the voice is too quiet.", YES, "the voice is too quiet."),
        ("Feedback. The answer was too slow.", YES, "The answer was too slow."),
        ("I have feedback. The voice is too fast.", YES, "The voice is too fast."),
        # Speech-to-text wrote no comma.
        ("Feedback the answer was too slow.", YES, "the answer was too slow."),
        ("Feedback your voice is too quiet", YES, "your voice is too quiet"),
        ("Feedback I like this app", YES, "I like this app"),
        ("Feedback I got disconnected twice", YES, "I got disconnected twice"),
        ("Feedback you gave me a wrong answer", YES, "you gave me a wrong answer"),
        ("Feedback the microphone is too quiet", YES, "the microphone is too quiet"),
        ("Feedback too slow", YES, "too slow"),
        ("I have feedback the voice is too fast", YES, "the voice is too fast"),
        # Not certain: ask.
        ("Feedback about the voice", MAYBE, "about the voice"),
        ("Feedback that helps is good", MAYBE, "that helps is good"),
        ("Feedback the app is what?", MAYBE, "the app is what?"),
        ("Feedback, is that possible?", MAYBE, "is that possible?"),
        ("I want to give feedback about the last answer", MAYBE, ""),
        ("How do I give feedback?", MAYBE, ""),
        ("I want feedback", MAYBE, ""),
        # The word in a normal sentence.
        ("I got no feedback from the shop.", NO, ""),
        ("I have no feedback", NO, ""),
        ("I don't want to give feedback", NO, ""),
        ("Feedback from my doctor was good.", NO, ""),
        ("I have feedback from my doctor.", NO, ""),
        ("I want to give feedback to the shop", NO, ""),
        ("Feedback is important.", NO, ""),
        ("Feedback I got from the shop was bad.", NO, ""),
        ("Feedback the shop gave me was useful", NO, ""),
        ("Feedback my doctor sent me last week was good", NO, ""),
        ("Feedback we received yesterday looks good", NO, ""),
        ("I have feedback the doctor gave me", NO, ""),
        ("Feedback this week was good", NO, ""),
        ("Feedback form is on the table", NO, ""),
        ("The feedback the shop gave me was bad", NO, ""),
        ("My feedback was not nice", NO, ""),
        ("She gave feedback the answer was wrong", NO, ""),
        ("The microphone gives feedback.", NO, ""),
        ("I have feedback noise in my speaker", NO, ""),
        ("Do you want feedback?", NO, ""),
        ("Can you read the feedback form to me?", NO, ""),
        ("They asked me for feedback, what do I say?", NO, ""),
        ("What does the feedback button do?", NO, ""),
        ("", NO, ""),
    ],
)
def test_match(text, match, words) -> None:
    assert match_feedback(text) == (match, words)


class _Handle:
    def __init__(self, done: asyncio.Event | None = None) -> None:
        self.interrupted = False
        self._done = done

    async def wait_for_playout(self) -> None:
        if self._done is not None:
            await self._done.wait()


class _Session:
    """The parts of AgentSession that the dialog uses."""

    def __init__(self) -> None:
        self.said: list[tuple[str, bool]] = []  # (text, audio on)
        self.replies: list[str] = []
        self.audio = True
        self.hold: asyncio.Event | None = None
        self.last: _Handle | None = None
        self.output = SimpleNamespace(set_audio_enabled=self._set_audio)
        self.input_on = True
        self.input = SimpleNamespace(set_audio_enabled=lambda on: setattr(self, "input_on", on))
        self.commits: list[bool] = []  # the input state at each commit
        self.final_ready: asyncio.Event = asyncio.Event()

    def _set_audio(self, on: bool) -> None:
        self.audio = on

    def say(self, text: str, *, add_to_chat_ctx: bool) -> _Handle:
        assert add_to_chat_ctx is False
        self.said.append((text, self.audio))
        self.last = _Handle(self.hold)
        return self.last

    def commit_user_turn(self, *, transcript_timeout: float, skip_reply: bool):
        assert skip_reply
        self.commits.append(self.input_on)
        return asyncio.ensure_future(asyncio.wait_for(self.final_ready.wait(), transcript_timeout))

    def generate_reply(self, *, user_input: str) -> None:
        self.replies.append(user_input)


class _Store:
    def __init__(self) -> None:
        self.ok = True
        self.saved: list[dict] = []
        self.deleted: list[str] = []
        self.added: list[dict] = []
        self.gate: asyncio.Event | None = None

    async def save(self, item) -> bool:
        self.saved.append({"id": item.client_feedback_id, **item.payload()})
        if self.gate is not None:
            await self.gate.wait()
        return self.ok

    async def delete(self, item) -> bool:
        self.deleted.append(item.client_feedback_id)
        return self.ok

    def add(self, item) -> None:
        self.added.append(item.payload())

    async def aclose(self) -> None:
        pass


class _Sink:
    def __init__(self) -> None:
        self.emitted: list[dict] = []

    def emit(self, **kw) -> None:
        self.emitted.append(kw)


class _Call:
    def __init__(self, **state) -> None:
        self.state = SessionState(session_id="s1", caller_identity="caller-1", **state)
        self.session, self.store, self.sink = _Session(), _Store(), _Sink()
        self.settings = SimpleNamespace(
            feedback_enabled=True,
            feedback_silence_seconds=0.05,
            feedback_no_speech_seconds=0.15,
            feedback_more_seconds=0.1,
            feedback_max_seconds=60.0,
            wake_phrases=("hey assistant",),
        )
        self.flow = FeedbackFlow(
            session=self.session,
            state=self.state,
            sink=self.sink,
            settings=self.settings,
            store=self.store,
        )

    async def turn(self, text: str) -> bool:
        """The caller says one turn. True if the dialog took it."""
        self.flow.on_user_state("speaking")
        self.flow.on_user_state("listening")
        self.message = llm.ChatMessage(role="user", content=[text])
        taken = self.flow.on_turn(self.message)
        await asyncio.sleep(0.01)
        return taken

    async def until_idle(self) -> None:
        for _ in range(200):
            if not self.flow.active and not self.flow._tasks:
                return
            await asyncio.sleep(0.01)
        raise AssertionError(f"dialog still active: {self.flow._phase}")

    @property
    def said(self) -> list[str]:
        return [text for text, _ in self.session.said]


async def test_word_then_comment() -> None:
    call = _Call()
    assert not await call.turn("What is this button?")
    call.flow.note_answer("It is the power button.")
    assert await call.turn("Feedback.")
    assert call.said == [fb.ASK]
    assert await call.turn("The answers are good.")
    assert await call.turn("But they are too slow.")  # a pause inside the comment
    await call.until_idle()

    assert call.said == [fb.ASK, fb.SAVED]
    (saved,) = call.store.saved
    assert saved["comment"] == "The answers are good. But they are too slow."
    assert saved["status"] == "complete"
    assert saved["last_question"] == "What is this button?"
    assert saved["last_answer"] == "It is the power button."
    assert [e["text"] for e in call.sink.emitted] == call.said
    assert not await call.turn("And what is that one?")  # the call goes on


async def test_comment_in_the_same_turn_then_anything_else_once() -> None:
    call = _Call()
    assert await call.turn("Feedback, the answer was too slow.")
    assert call.said == [fb.SAVED_MORE]
    assert await call.turn("The voice is also too quiet. That's all.")
    await call.until_idle()

    assert call.said == [fb.SAVED_MORE, fb.SAVED]
    first, second = call.store.saved
    assert first["comment"] == "the answer was too slow."
    assert second["comment"] == "the answer was too slow. The voice is also too quiet"
    assert first["id"] == second["id"]


@pytest.mark.parametrize("answer", ["No.", "No, that's all.", "Nothing else, thanks.", None])
async def test_nothing_else(answer) -> None:
    call = _Call()
    await call.turn("Feedback, the answer was too slow.")
    if answer:
        assert await call.turn(answer)
    await call.until_idle()
    assert call.said == [fb.SAVED_MORE, fb.GO_ON]
    assert len(call.store.saved) == 1


async def test_cancel_after_the_save_deletes_it() -> None:
    call = _Call()
    await call.turn("Feedback, the answer was too slow.")
    await call.turn("Cancel that.")
    await call.until_idle()
    assert call.said[-1] == fb.DELETED
    assert call.store.deleted == [call.store.saved[0]["id"]]


@pytest.mark.parametrize("word", ["Cancel.", "Never mind.", "Stop"])
async def test_cancel_saves_nothing(word) -> None:
    call = _Call()
    await call.turn("Feedback")
    await call.turn("The answers")
    assert await call.turn(word)
    await call.until_idle()
    assert call.said == [fb.ASK, fb.CANCELLED]
    assert call.store.saved == []


async def test_a_request_for_a_person_is_no_comment() -> None:
    """It ends the dialog, and the turn goes to PersonRequest (#2742)."""
    call = _Call()
    await call.turn("Feedback")
    assert await call.turn("The answers are slow.")
    assert not await call.turn("I want to talk to a person, please.")
    await call.until_idle()
    assert [i["comment"] for i in call.store.added] == ["The answers are slow."]
    assert call.said == [fb.ASK]  # the next words come from PersonRequest

    call = _Call()
    await call.turn("Feedback, too slow.")  # saved, "Anything else?"
    assert not await call.turn("I need a human.")
    await call.until_idle()
    assert (len(call.store.saved), call.store.added) == (1, [])


@pytest.mark.parametrize(
    "danger",
    [
        "My chest hurts, I need a human.",
        "There is a fire.",
        "I smell gas in the kitchen.",
        "Help, my husband fell and does not wake up.",
        # The patterns of outage.py do not know these: the request is enough.
        "I feel dizzy and my arm is numb, I need a human.",
        "The outlet is hot and it smells strange, I need a person.",
    ],
)
async def test_a_danger_leaves_the_dialog(danger) -> None:
    for before in (["Feedback"], ["Feedback", "It is slow."], ["Feedback, too slow."]):
        call = _Call()
        for words in before:
            await call.turn(words)
        assert not call.flow.claims(danger)  # the AI can start at once
        assert not await call.turn(danger)
        said = list(call.said)
        await call.until_idle()
        assert call.said == said  # no prompt of the dialog over the advice
        assert not await call.turn("What now?")

    call = _Call()  # the answer to "Do you want to leave feedback?"
    await call.turn("Feedback about the voice")
    assert not await call.turn(danger)
    await call.until_idle()
    assert (call.store.saved, call.store.added) == ([], [])


async def test_a_danger_in_the_first_turn() -> None:
    call = _Call()
    assert not await call.turn("Feedback, there is a fire.")
    assert call.said == []


async def test_a_comment_that_sounds_like_a_danger_is_saved() -> None:
    call = _Call()
    await call.turn("Feedback")
    await call.turn("The app is good.")
    assert not await call.turn("When I said there is a fire, the answer took too long.")
    await call.until_idle()
    (added,) = call.store.added
    assert added["comment"].endswith("good. When I said there is a fire, the answer took too long.")


@pytest.mark.parametrize(
    "comment",
    [
        "The app is freezing all the time.",
        "The picture freezes when I walk.",
        "The answer about my pills was wrong.",
        "My phone gets hot during the call.",
        "I think the smoke alarm answer was too long.",
        "It told me to call the emergency number, but I only asked about a candle.",
        "The assistant did not answer when I had chest pain last week.",
        "It should know what to do in an emergency.",
        "It helped me with the socket, thank you.",
    ],
)
async def test_a_normal_comment_stays_a_comment(comment) -> None:
    call = _Call()
    await call.turn("Feedback")
    assert call.flow.claims(comment)
    assert await call.turn(comment)
    await call.until_idle()
    assert call.store.saved[0]["comment"] == comment


async def test_a_request_with_other_words_is_also_saved() -> None:
    call = _Call()
    await call.turn("Feedback")
    await call.turn("It is slow.")
    assert not await call.turn("I want to talk to a person, the answers are bad.")
    await call.until_idle()
    (added,) = call.store.added
    assert added["comment"] == "It is slow. I want to talk to a person, the answers are bad."
    assert added["status"] == "partial"


async def test_words_about_a_person_without_a_request_stay_a_comment() -> None:
    call = _Call()
    await call.turn("Feedback")
    assert await call.turn("Nobody answered when I asked for a person.")
    assert await call.turn("I want to talk to a person when the camera is off.")  # not clear
    assert await call.turn("The person at the store was nice.")
    await call.until_idle()
    assert len(call.store.saved) == 1


async def test_with_a_supporter_a_request_stays_a_comment() -> None:
    call = _Call(mode=AgentMode.ASSISTED)
    await call.turn("Feedback")
    assert await call.turn("I want to talk to a person.")
    assert await call.turn("The voice is slow, I need a human.")


async def test_no_comment_asks_again_once() -> None:
    call = _Call()
    await call.turn("Feedback")
    await call.until_idle()
    assert call.said == [fb.ASK, fb.ASK_AGAIN, fb.NOTHING_SAVED]
    assert call.store.saved == []


async def test_uncertain_yes_uses_the_words() -> None:
    call = _Call()
    assert await call.turn("Feedback about the voice")
    assert call.said == [fb.CONFIRM]
    assert call.store.saved == []
    assert await call.turn("Yes please.")
    assert call.said == [fb.CONFIRM, fb.SAVED_MORE]
    assert call.store.saved[0]["comment"] == "about the voice"


async def test_uncertain_yes_without_words_listens() -> None:
    call = _Call()
    await call.turn("How do I give feedback?")
    await call.turn("Yes, I want to leave feedback.")
    assert call.said == [fb.CONFIRM, fb.ASK]


@pytest.mark.parametrize("answer", ["No.", None])
async def test_uncertain_no_gives_the_question_to_the_ai(answer) -> None:
    call = _Call()
    await call.turn("How do I give feedback?")
    if answer:
        assert await call.turn(answer)
    await call.until_idle()
    assert call.session.replies == ["How do I give feedback?"]
    assert call.store.saved == []


async def test_uncertain_then_other_words_go_to_the_ai() -> None:
    call = _Call()
    await call.turn("How do I give feedback?")
    assert not await call.turn("On the shop page.")
    assert call.message.text_content == "How do I give feedback? On the shop page."
    assert not call.flow.active


@pytest.mark.parametrize("state", [{"mode": AgentMode.ASSISTED}, {"ai_enabled": False}])
async def test_no_guess_in_a_call_between_people(state) -> None:
    call = _Call(**state)
    assert not await call.turn("How do I give feedback?")
    assert call.said == []


async def test_with_a_supporter_the_prompt_is_short() -> None:
    call = _Call(mode=AgentMode.ASSISTED)
    await call.turn("Feedback")
    assert call.said == [fb.ASK_SHORT]


async def test_ai_off_speaks_only_the_prompts() -> None:
    call = _Call(ai_enabled=False)
    call.session.audio = False
    await call.turn("Feedback")
    await call.turn("Too slow.")
    await call.until_idle()
    assert call.session.said == [(fb.ASK, True), (fb.SAVED, True)]
    assert call.session.audio is False


async def test_ai_off_during_a_prompt_repeats_it() -> None:
    call = _Call()
    call.session.hold = asyncio.Event()
    await call.turn("Feedback")
    call.state.ai_enabled = False  # ControlPlane.apply: interrupt, audio off
    call.session.audio = False
    call.session.last.interrupted = True
    call.session.hold.set()
    await asyncio.sleep(0.01)
    assert call.session.said == [(fb.ASK, True), (fb.ASK, True)]
    assert call.session.audio is False


async def test_the_silence_starts_after_the_prompt_and_the_speech() -> None:
    call = _Call()
    call.session.hold = asyncio.Event()
    await call.turn("Feedback")
    await asyncio.sleep(0.2)  # longer than the no-speech time
    assert call.said == [fb.ASK]
    call.session.hold.set()
    await call.turn("The answers")
    call.flow.on_user_state("speaking")  # goes on after a short pause
    await asyncio.sleep(0.15)
    assert call.store.saved == []


async def test_away_does_not_start_the_time_again() -> None:
    call = _Call()
    await call.turn("Feedback")
    timer = call.flow._timer
    call.flow.on_user_state("away")
    assert call.flow._timer is timer


async def test_maximum_time() -> None:
    call = _Call()
    call.settings.feedback_max_seconds = 0.0
    call.settings.feedback_silence_seconds = 30.0
    await call.turn("Feedback")
    await call.turn("A long comment")
    await call.until_idle()
    assert len(call.store.saved) == 1


async def test_save_failure_is_said() -> None:
    call = _Call()
    call.store.ok = False
    await call.turn("Feedback, too slow.")
    await call.until_idle()
    assert call.said == [fb.NOT_SAVED]


async def test_words_during_the_save_are_kept() -> None:
    call = _Call()
    call.store.gate = asyncio.Event()
    await call.turn("Feedback, too slow.")
    assert call.flow._phase is Phase.SAVING
    assert await call.turn("And too quiet.")
    call.store.gate.set()
    await asyncio.sleep(0.02)
    assert call.store.saved[-1]["comment"] == "too slow. And too quiet."
    assert call.said == [fb.SAVED_MORE]


async def test_caller_leaves_in_the_comment() -> None:
    call = _Call()
    await call.turn("Feedback")
    await call.turn("The answers are")
    call.flow.on_caller_left()
    await call.until_idle()
    assert [(s["comment"], s["status"]) for s in call.store.saved] == [
        ("The answers are", "partial")
    ]
    assert call.said == [fb.ASK]


async def test_job_ends_in_the_comment() -> None:
    call = _Call()
    await call.turn("Feedback")
    await call.turn("The answers are")
    await call.flow.aclose()
    assert [s["status"] for s in call.store.saved] == ["partial"]


def _speak(call: _Call) -> None:
    """The caller speaks, and the transcript is not ready."""
    call.flow.on_user_state("speaking")
    call.flow.on_user_state("listening")


async def test_hang_up_before_the_final_transcript() -> None:
    """The close waits for speech-to-text, and gives it silence to end on."""
    call = _Call()
    await call.turn("Feedback")
    _speak(call)
    closing = asyncio.create_task(call.flow.before_close())
    await asyncio.sleep(0.01)
    assert not closing.done()
    assert call.session.commits == [False] and call.session.input_on
    call.flow.on_transcript("The voice is too quiet.", True)
    call.session.final_ready.set()
    await closing
    await call.flow.aclose()
    assert [(s["comment"], s["status"]) for s in call.store.saved] == [
        ("The voice is too quiet.", "partial")
    ]


async def test_hang_up_saves_the_interim_words_at_once() -> None:
    call = _Call()
    await call.turn("Feedback")
    await call.turn("The answers are good.")
    call.flow.on_user_state("speaking")
    call.flow.on_transcript("but they are", False)
    call.flow.on_caller_left()
    await asyncio.sleep(0.01)
    assert call.store.saved[-1]["comment"] == "The answers are good. but they are"
    call.flow.on_transcript("But they are too slow.", True)
    await asyncio.sleep(0.01)
    assert call.store.saved[-1]["comment"] == "The answers are good. But they are too slow."
    assert len({s["id"] for s in call.store.saved}) == 1
    call.session.final_ready.set()


async def test_hang_up_before_the_first_turn_ends() -> None:
    call = _Call()
    _speak(call)
    call.flow.on_transcript("Feedback the answer was too slow.", True)
    await call.flow.before_close()
    await call.flow.aclose()
    assert [s["comment"] for s in call.store.saved] == ["the answer was too slow."]


@pytest.mark.parametrize("word", ["Cancel.", "Never mind."])
async def test_cancel_and_hang_up(word) -> None:
    call = _Call()
    await call.turn("Feedback")
    await call.turn("The answers are")
    _speak(call)
    call.flow.on_transcript(word, True)
    await call.flow.before_close()
    await call.flow.aclose()
    assert call.store.deleted == [call.store.saved[0]["id"]]


@pytest.mark.parametrize("words", ["What is this button?", "I got no feedback from the shop.", ""])
async def test_normal_words_at_the_end_are_not_feedback(words) -> None:
    call = _Call()
    await call.turn("Hello.")
    _speak(call)
    call.flow.on_transcript(words, True)
    await call.flow.before_close()
    await call.flow.aclose()
    assert call.store.saved == []


async def test_a_quiet_end_does_not_wait() -> None:
    call = _Call()
    await call.turn("What is this button?")
    call.flow.on_transcript("What is this button?", True)
    await asyncio.wait_for(call.flow.before_close(), 0.5)
    assert call.session.commits == []


async def test_caller_comes_back() -> None:
    call = _Call()
    await call.turn("Feedback")
    await call.turn("The answers are")
    call.flow.on_caller_left()
    call.flow.on_caller_back()
    await call.turn("Feedback, too slow.")
    assert [s["status"] for s in call.store.saved] == ["partial", "complete"]
    assert len({s["id"] for s in call.store.saved}) == 2


async def test_not_agreed_is_not_saved() -> None:
    call = _Call()
    await call.turn("Feedback about the voice")
    call.flow.on_caller_left()
    await call.flow.aclose()
    assert call.store.saved == []


async def test_switch_off() -> None:
    call = _Call()
    call.settings.feedback_enabled = False
    assert not await call.turn("Feedback")


async def test_agent_gives_the_turn_to_the_dialog_first(monkeypatch) -> None:
    """Also with the AI off, and the AI never answers such a turn."""
    call = _Call(ai_enabled=False)
    agent = SupportAgent(call.state, sink=call.sink)
    agent.feedback = call.flow
    with pytest.raises(agents.StopResponse):
        await agent.on_user_turn_completed(None, llm.ChatMessage(role="user", content=["Feedback"]))
    assert call.flow.active


# --- the save ----------------------------------------------------------------


def _store(handler) -> FeedbackStore:
    state = SessionState(session_id="s1", caller_identity="c")
    state._http = httpx.AsyncClient(
        base_url="http://test", transport=httpx.MockTransport(handler)
    )
    store = FeedbackStore(state)
    store.QUICK_WAITS = (0.0, 0.0)
    store.SLOW_WAIT = 0.01
    return store


def _item():
    call = _Call()
    call.flow._on_idle_turn("Feedback, too slow.")
    item = call.flow._item
    for task in call.flow._tasks:
        task.cancel()
    return item


async def test_store_saves_and_retries() -> None:
    seen: list[httpx.Request] = []

    def handler(request):
        seen.append(request)
        return httpx.Response(503 if len(seen) < 3 else 200, json={})

    item = _item()
    assert await _store(handler).save(item)
    assert {(r.method, r.url.path) for r in seen} == {
        ("PUT", f"/v1/sessions/s1/feedback/{item.client_feedback_id}")
    }
    assert json.loads(seen[-1].content)["comment"] == "too slow."


async def test_store_goes_on_in_the_background(caplog) -> None:
    calls = 0

    def handler(request):
        nonlocal calls
        calls += 1
        if calls <= 3:
            raise httpx.ConnectError("down: too slow.")
        return httpx.Response(200, json={})

    store = _store(handler)
    assert not await store.save(_item())
    await asyncio.wait_for(store._retry, 2)
    assert store._unsaved == {}
    assert "too slow" not in caplog.text  # no caller words in the log


async def test_no_save_after_a_delete() -> None:
    methods: list[str] = []

    async def handler(request):
        await asyncio.sleep(0.01)
        methods.append(request.method)
        return httpx.Response(503 if request.method == "PUT" else 204)

    store, item = _store(handler), _item()
    saving = asyncio.create_task(store.save(item))
    await asyncio.sleep(0)
    assert await store.delete(item)
    await saving
    await store.aclose()
    assert "PUT" not in methods[methods.index("DELETE") :]


async def test_store_last_try_at_the_end() -> None:
    calls = 0

    def handler(request):
        nonlocal calls
        calls += 1
        return httpx.Response(200, json={})

    store = _store(handler)
    store.add(_item())
    await store.aclose()
    assert calls == 1 and store._unsaved == {}
