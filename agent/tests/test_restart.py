"""The agent starts again during a call, and the speech of the supporter (#2689, #2684)."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

import httpx
import pytest
from livekit import rtc
from livekit.agents import llm

from agent import feedback as fb
from agent.main import _mode_at_start
from agent.replay import RESUMED, build_context
from agent.state import AgentMode, SessionState
from agent.support_transcriber import SupportTranscriber


def _row(role: str, text: str, **kw) -> dict:
    source = {"agent": "agent_llm", "caller": "agent_stt", "support": "support_stt"}[role]
    return {"role": role, "source": source, "text": text, "ai_enabled": True,
            "agent_mode": "SOLO", **kw}  # fmt: skip


def _said(ctx: llm.ChatContext) -> list[tuple[str, str]]:
    return [(m.role, m.text_content) for m in ctx.messages()]


async def _load(monkeypatch, transcript: httpx.Response) -> SessionState:
    def backend(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/transcript"):
            return transcript
        return httpx.Response(200, json={"caller_identity": "caller-1", "recording_allowed": True})

    real = httpx.AsyncClient
    monkeypatch.setattr(
        httpx, "AsyncClient", lambda **kw: real(transport=httpx.MockTransport(backend), **kw)
    )
    settings = SimpleNamespace(
        backend_url="http://backend", service_api_key="k", wake_phrases=("hey assistant",)
    )
    return await SessionState.load("s1", settings)


async def test_a_job_that_starts_again_has_the_old_words(monkeypatch) -> None:
    rows = [_row("agent", "Hello."), _row("caller", "What is this?"), _row("agent", "A valve.")]
    state = await _load(monkeypatch, httpx.Response(200, json={"utterances": rows}))
    assert state.resumed and state.recording_allowed
    assert _said(state.chat_context) == [
        ("assistant", "Hello."),
        ("user", "What is this?"),
        ("assistant", "A valve."),
    ]


@pytest.mark.parametrize(
    "answer",
    [
        httpx.Response(200, json={"utterances": []}),
        httpx.Response(500),
        httpx.Response(200, json={"utterances": [{"text": "a row without a role"}]}),
        httpx.Response(200, text="no json"),
    ],
)
async def test_no_old_words_do_not_stop_the_start(monkeypatch, answer) -> None:
    state = await _load(monkeypatch, answer)
    assert not state.resumed and _said(state.chat_context) == []


def _context(*rows: dict) -> list[str]:
    ctx = build_context(list(rows), addressed=lambda t: t.startswith("Hey assistant"))
    return [text for _, text in _said(ctx)]


def test_old_words_that_the_ai_must_not_have() -> None:
    lead = {"agent_mode": "ASSISTED"}
    assert _context(
        _row("caller", "One"),
        _row("caller", "AI is off", ai_enabled=False),
        _row("support", "Also off", ai_enabled=False),
        _row("caller", "To the supporter", **lead),
        _row("caller", "Hey assistant, to you", **lead),
        _row("support", "From the supporter", **lead),
    ) == ["One", "Hey assistant, to you", "[SUPPORT] From the supporter"]


@pytest.mark.parametrize(
    "dialog",
    [
        [_row("caller", "Feedback, it is slow."), _row("agent", fb.SAVED_MORE),
         _row("caller", "No."), _row("agent", fb.GO_ON)],
        [_row("caller", "Feedback."), _row("agent", fb.ASK), _row("caller", "It is slow."),
         _row("caller", "And loud."), _row("agent", fb.SAVED)],
        [_row("caller", "Feedback."), _row("agent", fb.ASK), _row("agent", fb.ASK_AGAIN),
         _row("caller", "It is slow."), _row("agent", fb.SAVED_MORE),
         _row("caller", "It is loud."), _row("agent", fb.SAVED)],
        # The job died in the dialog.
        [_row("caller", "Feedback."), _row("agent", fb.ASK), _row("caller", "It is slow."),
         _row("agent", RESUMED)],
        [_row("caller", "Feedback, it is slow."), _row("agent", RESUMED)],
        # Two rows of one turn.
        [_row("caller", "Feedback."), _row("caller", "It is slow."), _row("agent", RESUMED)],
        [_row("caller", "I want to give"), _row("caller", "feedback. It is slow."),
         _row("agent", RESUMED)],
        [_row("caller", "Feedback about the voice"), _row("agent", fb.CONFIRM),
         _row("caller", "Yes, it is slow."), _row("agent", fb.SAVED)],
    ],
)  # fmt: skip
def test_old_feedback_is_not_given_to_the_llm(dialog) -> None:
    before = [_row("caller", "What is this?"), _row("agent", "A valve.")]
    after = [_row("caller", "And that?"), _row("agent", "A pipe.")]
    kept = [t for t in _context(*before, *dialog, *after) if t != RESUMED]
    assert kept == ["What is this?", "A valve.", "And that?", "A pipe."]
    assert _context(*before, *dialog[:-1])[:2] == ["What is this?", "A valve."]
    assert not any("slow" in t for t in _context(*before, *dialog[:-1]))


def test_the_word_in_a_normal_sentence_stays() -> None:
    text = "I got no feedback from the shop."
    assert _context(_row("caller", text), _row("agent", "I see.")) == [text, "I see."]


# --- people in the room -----------------------------------------------------


def _room(*identities: str):
    return SimpleNamespace(
        remote_participants={
            i: SimpleNamespace(identity=i, track_publications={}) for i in identities
        }
    )


@pytest.mark.parametrize(
    ("stored", "people", "mode"),
    [
        (AgentMode.SOLO, [], AgentMode.SOLO),  # the normal start, before the caller
        (AgentMode.SOLO, ["caller-1", "support-1"], AgentMode.ASSISTED),
        (AgentMode.ASSISTED, ["caller-1"], AgentMode.SOLO),
        (AgentMode.WRAP_UP, ["caller-1"], AgentMode.SOLO),
        (AgentMode.WRAP_UP, [], AgentMode.WRAP_UP),
    ],
)
def test_mode_is_from_the_people_who_are_there(stored, people, mode) -> None:
    state = SessionState(session_id="s1", caller_identity="caller-1", mode=stored)
    assert _mode_at_start(_room(*people), state) is mode


# --- the supporter ----------------------------------------------------------


class _Agent:
    def __init__(self) -> None:
        self.chat_ctx = llm.ChatContext.empty()
        self.fail = False

    async def update_chat_ctx(self, ctx) -> None:
        if self.fail:
            raise RuntimeError
        self.chat_ctx = ctx


def _transcriber(monkeypatch, *, ai=True):
    monkeypatch.setattr("agent.support_transcriber.make_stt", lambda *a, **k: None)
    rows: list[str] = []
    errors: list[BaseException] = []
    agent = _Agent()
    t = SupportTranscriber(
        session=SimpleNamespace(history=llm.ChatContext.empty()),
        agent=agent,
        state=SimpleNamespace(ai_enabled=ai),
        sink=SimpleNamespace(emit=lambda **kw: rows.append(kw["text"])),
        settings=SimpleNamespace(effective_support_stt_model="x"),
        on_error=errors.append,
    )
    return t, agent, rows, errors


def _final(text: str):
    return SimpleNamespace(text=text, language="en", confidence=1.0)


async def test_every_sentence_of_the_supporter_is_kept(monkeypatch) -> None:
    t, agent, rows, errors = _transcriber(monkeypatch)
    for text in ("One.", "Two.", "Three."):
        await t._on_final("support-1", _final(text))
    assert rows == ["One.", "Two.", "Three."] and errors == []
    assert _said(agent.chat_ctx) == [
        ("user", "[SUPPORT] One."),
        ("user", "[SUPPORT] Two."),
        ("user", "[SUPPORT] Three."),
    ]


async def test_a_problem_with_the_context_does_not_stop_the_transcript(monkeypatch) -> None:
    t, agent, rows, errors = _transcriber(monkeypatch)
    agent.fail = True
    await t._on_final("support-1", _final("One."))
    await t._on_final("support-1", _final("Two."))
    assert rows == ["One.", "Two."] and len(errors) == 2


async def test_with_the_ai_off_the_supporter_is_only_in_the_transcript(monkeypatch) -> None:
    t, agent, rows, _ = _transcriber(monkeypatch, ai=False)
    await t._on_final("support-1", _final("One."))
    assert rows == ["One."] and _said(agent.chat_ctx) == []


async def test_a_supporter_who_is_already_there_is_heard(monkeypatch) -> None:
    t, *_ = _transcriber(monkeypatch)
    heard: list[str] = []

    async def attach(track, identity) -> None:
        heard.append(track.sid)
        await asyncio.sleep(60)

    t.attach = attach
    handlers = {}
    track = SimpleNamespace(sid="TR_1", kind=rtc.TrackKind.KIND_AUDIO)
    video = SimpleNamespace(sid="TR_2", kind=rtc.TrackKind.KIND_VIDEO)

    def person(identity: str, *tracks):
        publications = {x.sid: SimpleNamespace(track=x) for x in tracks}
        return SimpleNamespace(identity=identity, track_publications=publications)

    supporter = person("support-1", track, video)
    room = SimpleNamespace(
        on=lambda name: lambda f: handlers.setdefault(name, f),
        remote_participants={"a": person("caller-1", track), "b": supporter},
    )
    await t.watch(room)
    await asyncio.sleep(0)
    assert heard == ["TR_1"]
    # livekit-rtc gives three arguments.
    handlers["track_unsubscribed"](video, None, supporter)
    await asyncio.sleep(0)
    assert not t._task.done()
    handlers["track_unsubscribed"](track, None, supporter)
    await asyncio.wait([t._task], timeout=1)
    assert t._task.cancelled()
