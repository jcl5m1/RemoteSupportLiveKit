"""Failure reports of the agent worker (#2616).

The worker reports what only it can see: an error of the STT, LLM or TTS, no
answer, and a slow answer. The backend stores them in ``session_failures``
(backend/app/services/failures.py).

A report holds codes and numbers only. It never holds speech, or an error
message, because a provider can put the caller's words in it. A report must
never break a call: all errors in this module are logged and dropped.
"""

from __future__ import annotations

import asyncio
import logging
import re
from collections.abc import Callable
from datetime import UTC, datetime

import httpx
from livekit import rtc
from ulid import ULID

logger = logging.getLogger("support-agent.failures")

MAX_ATTEMPTS = 4
MAX_REPORTS = 50  # for one job; the backend also has a limit


def error_code(exc: BaseException) -> str:
    """Class name plus HTTP status, for example ``APIStatusError:429``."""
    status = getattr(exc, "status_code", None)
    raw = type(exc).__name__
    if isinstance(status, int) and status > 0:
        raw = f"{raw}:{status}"
    return re.sub(r"[^A-Za-z0-9_.:-]", "_", raw)[:80]


class FailureReporter:
    """Sends reports in the background. Every public method is safe to call
    from a LiveKit callback: it does not block and does not raise."""

    def __init__(
        self,
        session_id: str,
        settings,
        *,
        client: httpx.AsyncClient | None = None,
        retry_seconds: float = 1.0,
    ) -> None:
        # Own client: SessionState has none yet when the load of the state fails.
        self._http = client or httpx.AsyncClient(
            base_url=settings.backend_url.rstrip("/"),
            headers={"X-Service-Key": settings.service_api_key},
            timeout=10.0,
        )
        self._path = f"/v1/sessions/{session_id}/failures"
        self._retry_seconds = retry_seconds
        self._tasks: set[asyncio.Task] = set()
        self._count = 0
        self._on_close: Callable[[], None] | None = None

    def report(self, failure_type: str, **detail) -> None:
        if self._count >= MAX_REPORTS:
            return
        self._count += 1
        logger.warning("session failure: %s %s", failure_type, detail)
        body = {
            "failures": [
                {
                    # The backend drops a second report with the same id, so a
                    # retry of the POST is safe.
                    "client_failure_id": str(ULID()),
                    "type": failure_type,
                    "occurred_at": datetime.now(UTC).isoformat(),
                    "detail": {k: v for k, v in detail.items() if v is not None},
                }
            ]
        }
        task = asyncio.create_task(self._send(body))
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    def error(self, component: str, exc: BaseException) -> None:
        self.report("agent_error", component=component, code=error_code(exc))

    def on_close(self, callback: Callable[[], None]) -> None:
        """``callback`` runs first in ``aclose`` and can still report."""
        self._on_close = callback

    async def _send(self, body: dict) -> None:
        for attempt in range(MAX_ATTEMPTS):
            try:
                r = await self._http.post(self._path, json=body)
                r.raise_for_status()
                return
            except httpx.HTTPStatusError as exc:
                if exc.response.status_code < 500:
                    logger.error("failure report refused: HTTP %d", exc.response.status_code)
                    return
            except Exception as exc:  # noqa: BLE001
                logger.warning("failure report not sent: %s", type(exc).__name__)
            await asyncio.sleep(self._retry_seconds * 2**attempt)
        logger.error("failure report lost after %d attempts", MAX_ATTEMPTS)

    async def aclose(self) -> None:
        """Shutdown callback: finish the open reports, for a limited time."""
        try:
            if self._on_close is not None:
                self._on_close()
            if self._tasks:
                await asyncio.wait(set(self._tasks), timeout=8.0)
            await self._http.aclose()
        except Exception:
            logger.exception("failure reporter did not close cleanly")


class AnswerWatch:
    """Measures the time from the end of the caller's speech to the start of the
    agent's voice.

    ``expect_answer`` starts the wait. Voice after ``slow_seconds`` is a slow
    answer. No voice in ``no_answer_seconds`` is no answer. ``may_speak`` is
    False when the agent must be silent (AI off, call at its end): then silence
    is correct. New speech of the caller restarts the wait, because the caller
    can add to a question.
    """

    def __init__(
        self,
        reporter: FailureReporter,
        *,
        slow_seconds: float,
        no_answer_seconds: float,
        may_speak: Callable[[], bool] = lambda: True,
    ) -> None:
        self._reporter = reporter
        self._slow = slow_seconds
        self._no_answer = no_answer_seconds
        self._may_speak = may_speak
        self._since: float | None = None  # start of the wait; None = no wait
        self._speech_end: float | None = None
        self._caller_speaks = False
        self._timer: asyncio.TimerHandle | None = None

    @staticmethod
    def _now() -> float:
        return asyncio.get_running_loop().time()

    def _arm(self) -> None:
        self._disarm()
        if self._since is None or self._caller_speaks:
            return
        loop = asyncio.get_running_loop()
        self._timer = loop.call_at(self._since + self._no_answer, self._timeout)

    def _disarm(self) -> None:
        if self._timer is not None:
            self._timer.cancel()
            self._timer = None

    def _report(self, failure_type: str, elapsed: float, limit: float) -> None:
        if self._may_speak():
            self._reporter.report(
                failure_type, elapsed_ms=int(elapsed * 1000), limit_ms=int(limit * 1000)
            )

    def expect_answer(self) -> None:
        now = self._now()
        # The turn is committed a moment after the speech ends. The caller's
        # wait starts at the end of the speech.
        recent = self._speech_end is not None and now - self._speech_end < 10
        self._since = self._speech_end if recent else now
        self._speech_end = None
        self._arm()

    def caller_state(self, speaking: bool) -> None:
        self._caller_speaks = speaking
        if speaking:
            self._disarm()
            return
        self._speech_end = self._now()
        if self._since is not None:
            self._since = self._speech_end
            self._arm()

    def agent_speaks(self) -> None:
        since, self._since = self._since, None
        self._disarm()
        if since is not None and (elapsed := self._now() - since) >= self._slow:
            self._report("agent_slow_answer", elapsed, self._slow)

    def _timeout(self) -> None:
        since, self._since = self._since, None
        self._timer = None
        if since is not None:
            self._report("agent_no_answer", self._now() - since, self._no_answer)

    def caller_gone(self) -> None:
        """The caller left, or the job ends. A caller who left after a long
        wait got no answer; a short wait is a normal hang-up."""
        since, self._since = self._since, None
        self._disarm()
        if since is not None and (elapsed := self._now() - since) >= self._slow:
            self._report("agent_no_answer", elapsed, self._no_answer)


def wire_failure_sources(
    session, room: rtc.Room, caller_identity: str, reporter: FailureReporter, watch: AnswerWatch
) -> None:
    """Connect the agent session and the room to the reporter and the watch."""
    reporter.on_close(watch.caller_gone)

    @session.on("agent_state_changed")
    def _on_agent_state(ev) -> None:
        if ev.new_state == "speaking":
            watch.agent_speaks()

    @session.on("user_state_changed")
    def _on_user_state(ev) -> None:
        if ev.new_state == "speaking":
            watch.caller_state(True)
        elif ev.old_state == "speaking":
            watch.caller_state(False)

    @session.on("error")
    def _on_error(ev) -> None:
        # The SDK retries a recoverable error by itself.
        if getattr(ev.error, "recoverable", False):
            return
        cause = getattr(ev.error, "error", ev.error)
        component = str(getattr(ev.error, "type", "session")).removesuffix("_error")
        if not isinstance(cause, BaseException):
            cause = RuntimeError()
        reporter.error(re.sub(r"[^A-Za-z0-9_.:-]", "_", component)[:80] or "session", cause)

    @session.on("close")
    def _on_close(ev) -> None:
        if getattr(ev.reason, "value", ev.reason) == "error":
            reporter.report("agent_error", component="session", code="closed_by_error")

    @room.on("participant_disconnected")
    def _on_disconnect(p: rtc.RemoteParticipant) -> None:
        if p.identity == caller_identity:
            watch.caller_gone()
