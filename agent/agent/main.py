"""LiveKit agent worker entrypoint. Design: docs/05-agent-design.md.

The one thing to keep straight while working in this file:

    The agent HEARS both humans but SPEAKS to only the caller.

That asymmetry is enforced *structurally*, not by prompting:

  * ``AgentSession`` is bound to the caller via
    ``RoomOptions.participant_identity``. Its VAD, turn detection, STT and
    reply generation only ever see the caller's audio.
  * Support audio is handled by ``SupportTranscriber``, which has no reference
    to ``generate_reply``. There is no code path from support speech to agent
    speech.

Prompt instructions in prompts.py are defence in depth on top of that. Do not
let them become the primary mechanism -- an LLM told "stay quiet" will
eventually decide it has been addressed.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import sys
from collections.abc import Awaitable, Callable
from typing import Literal

from livekit import agents, api, rtc
from livekit.agents import Agent, AgentSession, llm, room_io
from ulid import ULID

from . import gemma, models, outage, plan, voice_tap
from .appointment import Appointment
from .config import get_agent_settings
from .control import ControlPlane
from .failures import AnswerWatch, FailureReporter, wire_failure_sources
from .feedback import FeedbackFlow
from .join_notice import JoinNotice
from .person_request import PersonRequest, earlier_alert, has_unanswered
from .prompts import compose_instructions, is_direct_address
from .replay import RESUMED
from .state import AgentMode, SessionState
from .support_transcriber import SupportTranscriber
from .transcript_sink import TranscriptSink
from .vision_input import NO_CAMERA_NOTE, VISION_NOTE, CallerCamera
from .voice_upload import VoiceUploader
from .warmup import warm_up

logger = logging.getLogger("support-agent")

# The default prod load threshold (0.7) measures whole-system CPU and sheds
# jobs on shared hosts; keep accepting jobs unless the box is truly saturated.
server = agents.AgentServer(
    setup_fnc=warm_up,
    load_threshold=float(os.environ.get("AGENT_LOAD_THRESHOLD", "0.95")),
    # Local health page of the worker. 0: a free port, for a second worker on a host.
    port=int(os.environ.get("AGENT_STATUS_PORT", "8081")),
)


NO_WORDS_SECONDS = 2.0


class SupportAgent(Agent):
    def __init__(
        self,
        state: SessionState,
        sink: TranscriptSink,
        camera: CallerCamera | None = None,
        watch: AnswerWatch | None = None,
    ) -> None:
        self._watch = watch
        self._state = state
        self._sink = sink
        self._camera = camera
        self._early_refused = False  # the last request for a turn was not made
        # The picture of the last request: when its frame came, None without a frame.
        # False: the request still waits for a frame.
        self._picture: float | None | Literal[False] = False
        self._turn_checked: str | None = None  # id of the turn that passed the hook
        self._early_turn: str | None = None  # the same, before the supporter could speak
        self.feedback: FeedbackFlow | None = None  # set when the session exists
        self.join_notice: JoinNotice | None = None
        self.person_request: PersonRequest | None = None
        self.emergency: Callable[[list], Awaitable[bool]] | None = None  # GuardedLLM.is_emergency
        # When the caller started to speak: each time since the last turn, and before it.
        self._starts: list[float] = []
        self._earlier_starts: list[float] = []
        self._segment_began: float | None = None
        self._segment_ended = 0.0
        self._words_heard = False
        super().__init__(
            instructions=self._with_vision(
                compose_instructions(state.mode, support_unverified=state.support_unverified)
            )
        )

    def _with_vision(self, instructions: str) -> str:
        return instructions + (VISION_NOTE if self._camera is not None else NO_CAMERA_NOTE)

    async def update_instructions(self, instructions: str) -> None:
        # Mode changes (main.py, control.py) recompose the prompt; keep the note.
        await super().update_instructions(self._with_vision(instructions))

    async def on_exit(self) -> None:
        # The session closes after this. Speech-to-text still runs here.
        try:
            if self.feedback is not None:
                await self.feedback.before_close()
        finally:
            # The last words can start an early answer. livekit-agents 1.6.10 does
            # not cancel an answer that starts here and waits 60 s for it (#2760;
            # 1.8.0 does). This cancels it; the words stay in the transcript.
            self.session.interrupt(force=True)

    def _may_answer(self, text: str) -> bool:
        if not self._state.ai_enabled:
            return False
        # A supporter who cannot speak yet does not lead (#2755).
        leads = self._state.mode is AgentMode.ASSISTED and not self._nobody_leads_yet()
        return not leads or is_direct_address(
            text, wake_phrases=get_agent_settings().wake_phrases
        )

    def _nobody_leads_yet(self) -> bool:
        return self._state.supporter_waits or (
            self.join_notice is not None and self.join_notice.words_began_early()
        )

    def _may_answer_turn(self, turn: llm.ChatMessage) -> bool:
        """Also the turn that the hook accepted before the supporter could speak."""
        accepted = self._state.ai_enabled and turn.id == self._early_turn
        return accepted or self._may_answer(turn.text_content or "")

    async def llm_node(self, chat_ctx, tools, model_settings):
        """The gate and the picture, at the time of the LLM request.

        The SDK can start the request before ``on_user_turn_completed`` (early
        answer generation, #2668), so both belong here, not only in the hook.
        No request goes out while the AI is off or a support person leads, or for
        spoken feedback (#2684).
        """
        last = next(
            (
                i
                for i in reversed(chat_ctx.items)
                if isinstance(i, llm.ChatMessage) and i.role in ("user", "assistant")
            ),
            None,
        )
        if not self._state.ai_enabled:
            self._early_refused = True
            return
        # Without a caller turn that waits (the greeting), nobody spoke to answer.
        if last is not None and last.role == "user":
            text = last.text_content or ""
            given = self.join_notice.given if self.join_notice is not None else None
            self._early_refused = not self._may_answer_turn(last) or (
                last.id not in (self._turn_checked, given)
                and (
                    any(
                        flow is not None and flow.claims(text)
                        for flow in (self.feedback, self.join_notice, self.person_request)
                    )
                    # An early request does not know yet when the caller started to speak.
                    or plan.risk(chat_ctx.items).says in ("yes", "repeat", "no", "unsure")
                )
            )
            if self._early_refused:
                return
            if self._camera is not None:
                self._picture = False
                await self._camera.wait_for_frame()
                self._early_refused = not self._may_answer_turn(last)
                if self._early_refused:  # AI off or a support person since then
                    return
                self._picture = self._camera.stamp
                chat_ctx = self._camera.with_picture(chat_ctx)
        async for chunk in Agent.default.llm_node(self, chat_ctx, tools, model_settings):
            yield chunk

    async def on_user_turn_completed(self, turn_ctx, new_message) -> None:
        """The direct-address gate (FR-3.5, docs/05 § direct address).

        This runs on the CALLER's finalized turn only -- support never reaches
        here. In ASSISTED mode the agent stays silent unless the caller has
        actually addressed it.

        Suppressing generation *before* the LLM call, rather than generating and
        discarding, is what keeps a long human-to-human call from costing LLM
        tokens. It is a cost control as much as a behavioural one.
        """
        # The transcript gets this turn from ``user_input_transcribed``
        # (_wire_transcript_sources). Do not emit it here too.

        if self._starts:
            # LiveKit has the start of the last part of the speech. The consent needs the first.
            began = new_message.metrics.get("started_speaking_at", self._starts[0])
            new_message.metrics["started_speaking_at"] = min(began, self._starts[0])
        self._earlier_starts = self._starts[1:] or self._starts
        self._starts = [] if self._segment_began is None else [self._segment_began]
        self._words_heard = False

        # "End the call" and its confirmation: no reply, and no feedback text.
        if self.join_notice is not None and self.join_notice.claims_turn():
            raise agents.StopResponse()

        # Before the gates below: feedback also works with the AI off and
        # without a wake phrase.
        if self.feedback is not None and self.feedback.on_turn(new_message):
            if self.person_request is not None and self.person_request.appointment is not None:
                self.person_request.appointment.close()
            raise agents.StopResponse()

        risk = plan.Risk()
        if self._may_answer(new_message.text_content or ""):
            before = turn_ctx.items if turn_ctx is not None else []
            risk = plan.risk([*(i for i in before if i.id != new_message.id), new_message])
            if risk.says in ("yes", "no"):
                self._record_consent(risk)

        # An answer in the dialog of an appointment with other words: first look for an emergency.
        dialog = self.person_request.appointment if self.person_request is not None else None
        if dialog is not None and dialog.is_unclear(new_message.text_content or ""):
            turns = [*(turn_ctx.items if turn_ctx is not None else []), new_message]
            if self.emergency is not None and await self.emergency(turns):
                dialog.close()

        # "I want to talk to a person": the answer is fixed text. With more words in the
        # turn, for example an emergency, the LLM answers first.
        if self.person_request is not None and self.person_request.on_turn(
            new_message.text_content or "", risk.says, lambda: self._record_consent(risk)
        ):
            raise agents.StopResponse()

        if not self._may_answer(new_message.text_content or ""):
            raise agents.StopResponse()
        self._turn_checked = new_message.id
        if self._nobody_leads_yet():
            self._early_turn = new_message.id
        if self.join_notice is not None:
            self.join_notice.turn_passed(new_message.text_content or "")
        # A caller can ask before the first camera frame, or switch the camera off.
        old_picture = (
            self._camera is not None
            and self._picture is not False
            and self._camera.outdated(self._picture)
        )
        if self._early_refused or old_picture:
            # The AI may answer since a moment ago (AI switched on, the support
            # person left, or the words were no feedback). The SDK would use the
            # early answer, which is empty or has the wrong picture. It makes a new
            # request when the context changes: a new id is enough.
            self._early_refused = False
            if turn_ctx.items:
                turn_ctx.items[-1] = turn_ctx.items[-1].model_copy(
                    update={"id": f"item_{ULID()}"}
                )
        if self._watch is not None:
            self._watch.expect_answer()

    def on_user_state(self, ev) -> None:
        if ev.new_state != "speaking":
            if self._segment_began is not None:
                self._segment_ended, self._segment_began = ev.created_at, None
            return
        self._segment_began = ev.created_at
        # A cough some time ago is not the start of this turn. Words come a moment after the speech.
        cough = not self._words_heard and ev.created_at - self._segment_ended > NO_WORDS_SECONDS
        self._starts = [ev.created_at] if cough else [*self._starts, ev.created_at]

    def on_user_words(self, ev) -> None:
        if ev.transcript.strip():
            self._words_heard = True
            if not self._starts:  # "Yes." was a turn when the next words were spoken already
                self._starts = self._earlier_starts[:1]

    def _record_consent(self, risk: plan.Risk) -> None:
        """Only for a complete turn. An early request can be for half of a sentence."""
        if risk.says:  # a clear wish for a person without our question: no record
            self._sink.record_responsibility(
                accepted=risk.says == "yes",
                text_version=plan.RISK_TEXT_VERSION,
                asked=plan.RISK_QUESTION,
                question=risk.question,
                words=risk.words,
            )


@server.rtc_session(agent_name="support-agent")
async def entrypoint(ctx: agents.JobContext) -> None:
    settings = get_agent_settings()
    meta = json.loads(ctx.job.metadata or "{}")
    reporter = FailureReporter(meta["session_id"], settings)
    ctx.add_shutdown_callback(reporter.aclose)
    try:
        await _run_session(ctx, meta, settings, reporter)
    except Exception as exc:
        # The caller hears nothing in this case, so it must be in the log.
        reporter.error("start", exc)
        raise


def start_options(caller_identity: str) -> dict:
    """Options for ``AgentSession.start``: the caller's audio is the only input."""
    return {
        # No copy of the audio, transcript or logs in LiveKit Cloud (#2628). Without
        # this, a dashboard setting decides.
        "record": False,
        "session_host": False,
        "room_options": room_io.RoomOptions(
            # THE critical line. Binds the entire input pipeline to the caller.
            participant_identity=caller_identity,
            text_input=False,
            audio_input=room_io.AudioInputOptions(pre_connect_audio=False),
            video_input=False,        # no vision task; don't pay for video
            audio_output=True,
            text_output=False,        # still crashes if true before connected
            close_on_disconnect=False,  # survive a mobile reconnect blip
        ),
    }


async def _run_session(
    ctx: agents.JobContext, meta: dict, settings, reporter: FailureReporter
) -> None:
    # Reconcile durable state from the backend. The worker is stateless per job
    # (NFR-5); Postgres is the source of truth for ai_enabled and mode.
    state = await SessionState.load(meta["session_id"], settings)
    state.watch_start()
    ctx.add_shutdown_callback(state.stop_watch)

    sink = TranscriptSink(state=state, settings=settings)
    ctx.add_shutdown_callback(sink.flush_and_close)

    tts = models.make_agent_tts(
        settings,
        session_id=state.session_id,
        # The call continues with tones, so no session error reports this.
        on_failed=lambda: reporter.report("agent_error", component="tts", code="speech_failed"),
    )

    # Our own Gemma. While it is down, the caller hears a message (#2634).
    llm_guard = models.make_agent_llm(
        settings,
        on_down=lambda code: reporter.report("agent_error", component="llm", code=f"down:{code}"),
        on_up=lambda: _say_ai_is_back(session, state),
        on_refused=lambda code: reporter.report(
            "agent_error", component="llm", code=f"refused:{code}"
        ),
    )
    ctx.add_shutdown_callback(llm_guard.aclose)

    # LiveKit Inference IDs, or ``local:`` self-hosted models (agent/models.py).
    # Local STT is utterance-at-a-time, so the session needs a VAD to cut speech.
    extra: dict = {}
    if models.is_local(settings.stt_model):
        extra["vad"] = models.vad()
    turn_kwargs: dict = {}
    if settings.turn_detector_version != "auto":
        turn_kwargs["version"] = settings.turn_detector_version

    session = AgentSession(
        stt=models.make_stt(settings.stt_model, settings),
        llm=llm_guard,
        tts=tts,
        turn_handling=agents.TurnHandlingOptions(
            turn_detection=agents.inference.TurnDetector(**turn_kwargs),
            # The caller can say "end the call" during the notice (join_notice.py).
            interruption={"discard_audio_if_uninterruptible": False},
        ),
        **extra,
        userdata=state,
    )

    camera = CallerCamera(meta["caller_identity"]) if settings.agent_vision else None
    watch = AnswerWatch(
        reporter,
        slow_seconds=settings.slow_answer_seconds,
        no_answer_seconds=settings.no_answer_seconds,
        may_speak=lambda: state.ai_enabled and state.mode is not AgentMode.WRAP_UP,
    )
    wire_failure_sources(session, ctx.room, state.caller_identity, reporter, watch)
    agent = SupportAgent(state, sink=sink, camera=camera, watch=watch)
    session.on("user_state_changed", agent.on_user_state)
    session.on("user_input_transcribed", agent.on_user_words)
    agent.feedback = FeedbackFlow(session=session, state=state, sink=sink, settings=settings)
    agent.feedback.attach()
    ctx.add_shutdown_callback(agent.feedback.aclose)
    if state.chat_context.messages:
        await agent.update_chat_ctx(state.chat_context)

    # Connect before session.start: RoomIO's transcription output reads
    # room.local_participant during start(), which raises "cannot access local
    # participant before connecting" on an unconnected room (every job crashed).
    await ctx.connect()
    if camera is not None:
        camera.attach(ctx.room)
        ctx.add_shutdown_callback(camera.aclose)
    await session.start(room=ctx.room, agent=agent, **start_options(meta["caller_identity"]))
    # Before the first word. The tap writes only with the caller's stored consent.
    voice = voice_tap.attach(session, state, settings, reporter)
    if voice is not None:
        ctx.add_shutdown_callback(voice.aclose)
    logger.info("session started for %s, mode=%s", state.session_id, state.mode.value)

    # Wire transcript capture and control plane BEFORE prompting the agent to
    # speak, otherwise the proactive greeting and early caller STT are lost.
    _wire_transcript_sources(session, state, sink, agent.feedback)

    # Support audio: STT only, no path to generate_reply.
    support_stt = SupportTranscriber(
        session=session,
        agent=agent,
        state=state,
        sink=sink,
        settings=settings,
        on_error=lambda exc: reporter.error("support_stt", exc),
    )
    await support_stt.watch(ctx.room)

    # AI toggle: room metadata (authoritative) + data messages (fast path).
    control = ControlPlane(session=session, agent=agent, state=state, settings=settings)
    control.attach(ctx.room)

    set_mode = _wire_mode_transitions(ctx, session, agent, state, support_stt)
    await set_mode(_mode_at_start(ctx.room, state))
    rooms = ctx.api.room
    agent.join_notice = JoinNotice(
        session=session,
        state=state,
        sink=sink,
        room=ctx.room,
        # Not the voice with the tone fallback: tones are not a notice.
        speech=None if settings.use_dummy_tts else models.make_tts(settings.tts_model, settings),
        permit_speech=lambda identity, allowed: rooms.update_participant(
            api.UpdateParticipantRequest(
                room=ctx.room.name,
                identity=identity,
                permission=api.ParticipantPermission(
                    can_subscribe=True, can_publish=allowed, can_publish_data=allowed
                ),
            )
        ),
        remove_supporter=lambda identity: rooms.remove_participant(
            api.RoomParticipantIdentity(room=ctx.room.name, identity=identity)
        ),
        answers=agent._may_answer,
        on_gate=lambda: _refresh_prompt(set_mode, state),
        delete_room=lambda: rooms.delete_room(api.DeleteRoomRequest(room=ctx.room.name)),
        on_error=lambda exc: reporter.error("join_notice", exc),
        wants_person=lambda text: (
            agent.person_request is not None and agent.person_request.wants(text)
        ),
    )
    agent.join_notice.attach()
    agent.join_notice.start_heartbeat()
    ctx.add_shutdown_callback(agent.join_notice.stop_heartbeat)

    async def remember(text: str) -> None:
        """The fixed text belongs to the conversation: transcript and LLM."""
        sink.emit(role="agent", identity="agent", source="agent_llm", text=text)
        agent.feedback.note_answer(text)
        context = agent.chat_ctx.copy()
        context.add_message(role="assistant", content=text)
        await agent.update_chat_ctx(context)

    agent.person_request = PersonRequest(
        state=state,
        session=session,
        room=ctx.room,
        say=agent.join_notice.say_fixed,
        remember=remember,
        on_error=lambda exc: reporter.error("person_request", exc),
        end_question_open=agent.join_notice.question_open,
        unanswered=lambda: has_unanswered(agent.chat_ctx),
        earlier=lambda: earlier_alert(agent.chat_ctx),
        offered=lambda text: plan.asks_for_person(agent.chat_ctx.items, text),
        after_emergency=lambda: outage.after_emergency(agent.chat_ctx.items),
        risk_open=lambda: plan.question_open(agent.chat_ctx.items),
    )
    if settings.appointment_offer:
        agent.person_request.appointment = Appointment(
            session=session,
            post=state.request_appointment,
            tell=agent.person_request.tell,
            yes=plan.says_yes,
            topic=lambda: plan.last_question(agent.chat_ctx.items),
            emergency=outage.is_emergency,
            other_question=agent.join_notice.question_open,
        )
    agent.person_request.attach()
    llm_guard.person_request = agent.person_request
    agent.emergency = llm_guard.is_emergency
    ctx.add_shutdown_callback(agent.person_request.aclose)
    await control.start_heartbeat()

    # In SOLO mode the instructions tell the agent to greet; because the input
    # pipeline is waiting on caller speech, prompt a proactive greeting now.
    if state.mode is AgentMode.SOLO and state.ai_enabled and state.resumed:
        logger.info("the agent is back in the call: session=%s", state.session_id)
        session.say(RESUMED)
    elif state.mode is AgentMode.SOLO and state.ai_enabled:
        logger.info("generating proactive greeting")
        watch.expect_answer()
        try:
            handle = await session.generate_reply(
                instructions="Greet the caller briefly and ask how you can help today."
            )
            logger.info("proactive greeting handle: %s", handle)
        except Exception as exc:
            logger.exception("proactive greeting failed")
            reporter.error("greeting", exc)


def _say_ai_is_back(session: AgentSession, state: SessionState, waited: bool = False) -> None:
    """The caller heard that the AI is not available; correct that."""
    if state.back_waits and not waited:
        return  # a second return during the same feedback: say it one time
    state.back_waits = False
    if not state.ai_enabled or state.mode is AgentMode.WRAP_UP or not session.llm.available:
        return
    try:
        feedback = getattr(session.current_agent, "feedback", None)
        if feedback is not None and feedback.active:  # not into the caller's spoken feedback
            state.back_waits = True
            asyncio.get_running_loop().call_later(1.0, _say_ai_is_back, session, state, True)
            return
        assisted = state.mode is AgentMode.ASSISTED
        session.say(gemma.BACK_ASSISTED if assisted else gemma.BACK)
    except RuntimeError:  # the session is closed
        logger.info("AI is back, but the session is closed")


def _mode_at_start(room: rtc.Room, state: SessionState) -> AgentMode:
    """The mode for the people who are in the room now. People who came or left
    while no agent was there cause no event, and the stored mode can be old."""
    people = [p.identity for p in room.remote_participants.values()]
    supporter = next((i for i in people if i.startswith("support-")), None)
    if supporter is not None:
        state.support_identity = supporter
        return AgentMode.ASSISTED
    if state.caller_identity in people:
        return AgentMode.SOLO
    return state.mode


async def _refresh_prompt(
    set_mode: Callable[[AgentMode], Awaitable[None]], state: SessionState
) -> None:
    """Read the mode only when this runs. The room calls its handlers in no fixed order,
    so at a join or a leave the mode possibly changes after the call of this function."""
    await set_mode(state.mode)


def _wire_mode_transitions(
    ctx: agents.JobContext,
    session: AgentSession,
    agent: SupportAgent,
    state: SessionState,
    support_stt: SupportTranscriber,
) -> Callable[[AgentMode], Awaitable[None]]:
    """Drive the SOLO / ASSISTED / WRAP_UP state machine.

    Re-composing instructions on every transition keeps the model's contract in
    sync with the state machine.
    """

    async def _set_mode(mode: AgentMode) -> None:
        changed = state.mode != mode
        state.mode = mode
        # Also without a mode change: the next supporter can be an unverified one.
        await agent.update_instructions(
            compose_instructions(
                mode,
                support_unverified=state.support_unverified,
                supporter_waits=state.supporter_waits,
            )
        )
        if changed:
            await state.report_mode()

    @ctx.room.on("participant_connected")
    def _on_connect(p: rtc.RemoteParticipant):
        if p.identity == state.caller_identity and agent.feedback is not None:
            agent.feedback.on_caller_back()
        if p.identity.startswith("support-"):
            state.support_identity = p.identity
            asyncio.create_task(_set_mode(AgentMode.ASSISTED))
        elif p.identity == state.caller_identity:
            # WRAP_UP ends when the caller is back (#2718).
            asyncio.create_task(_set_mode(_mode_at_start(ctx.room, state)))

    async def _after_support() -> None:
        """Read the mode only here: the task of the join possibly still waited."""
        if state.mode is AgentMode.ASSISTED:
            await _set_mode(AgentMode.SOLO)

    @ctx.room.on("participant_disconnected")
    def _on_disconnect(p: rtc.RemoteParticipant):
        if p.identity == state.caller_identity:
            if agent.feedback is not None:
                agent.feedback.on_caller_left()
            asyncio.create_task(_set_mode(AgentMode.WRAP_UP))
        elif p.identity.startswith("support-"):
            asyncio.create_task(_after_support())

    return _set_mode


def _wire_transcript_sources(
    session: AgentSession,
    state: SessionState,
    sink: TranscriptSink,
    feedback: FeedbackFlow | None = None,
) -> None:
    """Attach the caller and agent transcript sources.

    Interims are dropped (FR-6.3). Support's source is wired inside
    SupportTranscriber.
    """

    @session.on("user_input_transcribed")
    def _on_caller_stt(ev):
        logger.debug(
            "user_input_transcribed final=%s text=%s",
            ev.is_final,
            ev.transcript[:60] if ev.transcript else "",
        )
        if ev.is_final:
            sink.emit(
                role="caller",
                identity=state.caller_identity,
                source="agent_stt",
                text=ev.transcript,
                language=ev.language,
            )

    @session.on("conversation_item_added")
    def _on_agent_llm(ev):
        item = ev.item
        logger.debug(
            "conversation_item_added type=%s role=%s",
            type(item).__name__,
            getattr(item, "role", None),
        )
        if isinstance(item, llm.ChatMessage) and item.role == "assistant":
            text = item.text_content or ""
            if text:
                sink.emit(
                    role="agent",
                    identity="agent",
                    source="agent_llm",
                    text=text,
                )
                if feedback is not None:
                    feedback.note_answer(text)


def _run_worker() -> None:
    settings = get_agent_settings()
    if (
        settings.allow_degraded_start
        and (not settings.livekit_api_key or not settings.livekit_api_secret)
        and "start" in sys.argv
    ):
        logger.warning(
            "Agent worker in degraded mode: missing LiveKit credentials. "
            "The container will idle until credentials are provided."
        )
        asyncio.get_event_loop().run_forever()
    else:
        # The livekit.agents CLI reads LiveKit connection params from environment
        # variables rather than from our pydantic settings. Export them so a
        # caller can keep credentials in agent/.env and still use `python -m agent.main start`.
        os.environ.setdefault("LIVEKIT_URL", settings.livekit_url)
        os.environ.setdefault("LIVEKIT_API_KEY", settings.livekit_api_key)
        os.environ.setdefault("LIVEKIT_API_SECRET", settings.livekit_api_secret)
        if settings.agent_voice_dir and "start" in sys.argv:
            VoiceUploader(settings).start()
        agents.cli.run_app(server)


if __name__ == "__main__":
    _run_worker()
