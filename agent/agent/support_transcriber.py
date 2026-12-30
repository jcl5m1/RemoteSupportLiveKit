"""STT-only pipeline for the SUPPORT participant (FR-3.3, FR-3.4).

This class deliberately holds no reference to ``AgentSession.generate_reply``.
Support speech reaches the transcript and the agent's context, and stops there.
If you ever find yourself adding a reply path here, you are breaking the core
requirement -- add it to the caller pipeline instead.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable

from livekit import rtc
from livekit.agents import stt

from . import UNVERIFIED_SUPPORT_PREFIX
from .models import make_stt
from .replay import support_line

logger = logging.getLogger("support-agent.support-stt")


class SupportTranscriber:
    def __init__(
        self,
        *,
        session,
        agent,
        state,
        sink,
        settings,
        on_error: Callable[[BaseException], None] | None = None,
    ) -> None:
        self._on_error = on_error
        self._session = session
        self._agent = agent
        self._state = state
        self._sink = sink
        # A separate STT instance -- sharing one across two streams is not safe.
        self._stt = make_stt(settings.effective_support_stt_model, settings, streaming=True)
        self._task: asyncio.Task | None = None
        self._track_sid: str | None = None

    async def watch(self, room: rtc.Room) -> None:
        """Attach when the support participant publishes audio."""

        @room.on("track_subscribed")
        def _on_track_subscribed(
            track: rtc.Track,
            publication: rtc.TrackPublication,
            participant: rtc.RemoteParticipant,
        ):
            self._listen(track, participant.identity)

        @room.on("track_unsubscribed")
        def _on_track_unsubscribed(
            track: rtc.Track,
            publication: rtc.TrackPublication,
            participant: rtc.RemoteParticipant,
        ):
            if track.sid == self._track_sid and self._task is not None:
                self._task.cancel()

        # Tracks from before this job started cause no event: the supporter was
        # faster than the agent, or the job started again during the call.
        for participant in list(room.remote_participants.values()):
            for publication in participant.track_publications.values():
                if publication.track is not None:
                    self._listen(publication.track, participant.identity)

    def _listen(self, track: rtc.Track, identity: str) -> None:
        if not identity.startswith("support-") or track.kind != rtc.TrackKind.KIND_AUDIO:
            return
        if self._task is not None:
            self._task.cancel()  # the track of an older connection
        self._track_sid = track.sid
        self._task = asyncio.create_task(self.attach(track, identity))
        self._task.add_done_callback(self._task_done)

    def _task_done(self, task: asyncio.Task) -> None:
        """The task has no awaiter: without this, an STT failure is silent."""
        if task.cancelled() or (exc := task.exception()) is None:
            return
        logger.error("support transcription stopped", exc_info=exc)
        if self._on_error is not None:
            self._on_error(exc)

    async def attach(self, track: rtc.AudioTrack, identity: str) -> None:
        """Pump frames into STT, drain finals. Interims are discarded (FR-6.3)."""
        stream = self._stt.stream()
        audio_stream = rtc.AudioStream(track)

        async def _pump() -> None:
            async for ev in audio_stream:
                stream.push_frame(ev.frame)

        async def _drain() -> None:
            async for ev in stream:
                if ev.type == stt.SpeechEventType.FINAL_TRANSCRIPT:
                    alt = ev.alternatives[0]
                    await self._on_final(identity, alt)

        try:
            await asyncio.gather(_pump(), _drain())
        finally:
            await stream.aclose()

    async def _on_final(self, identity: str, alt: stt.SpeechData) -> None:
        """Persist, then inject as read-only context."""
        self._sink.emit(
            role="support",
            identity=identity,
            source="support_stt",
            text=alt.text,
            language=alt.language,
            confidence=alt.confidence,
        )

        # With the AI off, nothing that people say is kept for the LLM. A supporter
        # without sign-in must not be able to give the AI an instruction (#2624).
        if not self._state.ai_enabled or identity.startswith(UNVERIFIED_SUPPORT_PREFIX):
            return
        try:
            chat_ctx = self._agent.chat_ctx.copy()
            chat_ctx.add_message(role="user", content=[support_line(alt.text)])
            await self._agent.update_chat_ctx(chat_ctx)
        except Exception as exc:
            # The transcript is more important than the context of the AI.
            logger.exception("support speech not added to the context")
            if self._on_error is not None:
                self._on_error(exc)
