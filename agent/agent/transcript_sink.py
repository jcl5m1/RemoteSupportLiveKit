"""Buffered transcript writer -- the single owner of all three sources.

    caller speech  <- session.on("user_input_transcribed"), is_final only
    agent speech   <- session.on("conversation_item_added"), role == assistant
    support speech <- SupportTranscriber._on_final

Every emit is stamped with a ULID, the current mode, ai_enabled, and start_ms
measured from sessions.started_at. Batches on a 2s timer or 20 items and POSTs
to /v1/sessions/{id}/utterances, which is idempotent -- so retries are free.
"""

from __future__ import annotations

import asyncio
import logging
from datetime import UTC, datetime

import httpx
from ulid import ULID

logger = logging.getLogger("support-agent.sink")

BATCH_SIZE = 20
BATCH_INTERVAL_SECONDS = 2.0
# Wait this long for the session start, the zero point of all times. Then send
# with an estimate: a late transcript is worse than a time that is seconds off.
START_WAIT_SECONDS = 10.0
MAX_RETRIES = 5


class TranscriptSink:
    def __init__(self, *, state, settings) -> None:
        self._state = state
        self._settings = settings
        self._buffer: list[dict] = []
        # Items without a start time: id -> when they were said.
        self._said_at: dict[str, datetime] = {}
        self._lock = asyncio.Lock()
        self._flush_task: asyncio.Task | None = None
        self._closed = False

    def emit(
        self,
        *,
        role: str,
        identity: str,
        source: str,
        text: str,
        start_ms: int | None = None,
        end_ms: int | None = None,
        language: str | None = None,
        confidence: float | None = None,
    ) -> None:
        """Stamp and buffer an utterance for durable ingest."""
        if self._closed:
            logger.warning("emit called on closed sink; dropping utterance")
            return
        item_id = str(ULID())
        if start_ms is None:
            self._said_at[item_id] = datetime.now(UTC)
        self._buffer.append(
            {
                "client_utterance_id": item_id,
                "role": role,
                "identity": identity,
                "source": source,
                "start_ms": start_ms,
                "end_ms": end_ms,
                "text": text,
                "language": language,
                "confidence": confidence,
                "agent_mode": self._state.mode.value,
                "ai_enabled": self._state.ai_enabled,
            }
        )
        if len(self._buffer) >= BATCH_SIZE:
            asyncio.create_task(self.flush())
        else:
            self._schedule_timer_flush()

    def _schedule_timer_flush(self) -> None:
        """Start a timer flush for buffered items, unless one is pending.

        A timer flush that is running ``flush()`` calls this from inside that
        task, so the current task does not count as a pending timer.
        """
        if self._closed or not self._buffer:
            return
        task = self._flush_task
        if task is not None and not task.done() and task is not asyncio.current_task():
            return
        self._flush_task = asyncio.create_task(self._timer_flush())

    async def _timer_flush(self) -> None:
        await asyncio.sleep(BATCH_INTERVAL_SECONDS)
        await self.flush()

    def _waits_for_start(self) -> bool:
        if self._closed or self._state.started_at is not None or not self._said_at:
            return False
        oldest = min(self._said_at.values())
        return (datetime.now(UTC) - oldest).total_seconds() < START_WAIT_SECONDS

    def _set_times(self) -> None:
        """Fix the start times now. A retry must send the same values."""
        if self._said_at and self._state.started_at is None:
            logger.warning("session start not known: transcript times are an estimate")
        for item in self._buffer:
            said_at = self._said_at.pop(item["client_utterance_id"], None)
            if said_at is not None:
                item["start_ms"] = self._state.offset_ms(said_at)

    async def flush(self) -> None:
        """POST the buffered batch with exponential backoff.

        Never drop utterances on failure -- keep them buffered and retry. The
        endpoint dedupes on (session_id, client_utterance_id).
        """
        if self._state._http is None:
            return
        async with self._lock:
            if not self._buffer:
                return
            if self._waits_for_start():
                self._schedule_timer_flush()
                return
            self._set_times()
            batch = self._buffer[:]

        for attempt in range(MAX_RETRIES):
            try:
                r = await self._state._http.post(
                    f"/v1/sessions/{self._state.session_id}/utterances",
                    json={"utterances": batch},
                    timeout=30.0,
                )
                r.raise_for_status()
            except httpx.HTTPError as exc:
                wait = 2**attempt
                logger.warning(
                    "utterance batch failed (attempt %d/%d): %s; retrying in %ss",
                    attempt + 1,
                    MAX_RETRIES,
                    exc,
                    wait,
                )
                await asyncio.sleep(wait)
                continue

            async with self._lock:
                # Remove only the items that were successfully posted.
                posted_ids = {u["client_utterance_id"] for u in batch}
                self._buffer = [
                    u for u in self._buffer if u["client_utterance_id"] not in posted_ids
                ]
            # Items emitted during the POST found a flush task still running,
            # so emit scheduled no timer for them. Schedule one now, or they
            # wait until shutdown.
            self._schedule_timer_flush()
            return

        logger.error("utterance batch exhausted retries; %d items remain buffered", len(batch))

    async def flush_and_close(self) -> None:
        """Registered via ctx.add_shutdown_callback. Last chance to persist."""
        self._closed = True
        if self._flush_task is not None and not self._flush_task.done():
            self._flush_task.cancel()
            try:
                await self._flush_task
            except asyncio.CancelledError:
                pass
        await self.flush()
