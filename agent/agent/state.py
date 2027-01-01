"""Per-job session state. The worker is stateless (NFR-5); this is a cache of
what lives in Postgres, reconciled on start and on the 30s heartbeat.
"""

from __future__ import annotations

import asyncio
import enum
import logging
from dataclasses import dataclass, field
from datetime import UTC, datetime

import httpx
from livekit.agents import llm

from . import UNVERIFIED_SUPPORT_PREFIX

logger = logging.getLogger("support-agent.state")

START_POLL_SECONDS = 1.0


class AgentMode(str, enum.Enum):
    SOLO = "SOLO"
    ASSISTED = "ASSISTED"
    WRAP_UP = "WRAP_UP"


class StateLoadError(Exception):
    """Raised when the worker cannot hydrate state from the backend."""


@dataclass
class SessionState:
    session_id: str
    caller_identity: str
    support_identity: str | None = None
    mode: AgentMode = AgentMode.SOLO
    ai_enabled: bool = True
    metadata_version: int = 0
    # The caller's consent is stored and the session is recorded.
    recording_allowed: bool = False
    # The last alert to supporters, while nobody joined (#2666).
    support_alerted_at: datetime | None = None
    # Zero point for every transcript offset. Comes from the backend so it
    # matches the value the recordings are aligned against. The backend sets it
    # when the caller joins, which is often after this job loaded the session:
    # ``watch_start`` then fetches it.
    started_at: datetime | None = None
    # The zero point until ``started_at`` is known.
    loaded_at: datetime = field(default_factory=lambda: datetime.now(UTC))
    _start_task: asyncio.Task | None = field(default=None, repr=False)
    chat_context: llm.ChatContext = field(default_factory=llm.ChatContext)
    # A supporter without sign-in is there and cannot speak yet, because the caller did
    # not hear the notice (join_notice.py). Until then no support person leads.
    supporter_waits: bool = False
    # The agent spoke in this call before: this job started again (#2689).
    resumed: bool = False
    # "The AI is back" waits for the end of the caller's spoken feedback.
    back_waits: bool = False
    _http: httpx.AsyncClient | None = field(default=None, repr=False)

    @classmethod
    async def load(cls, session_id: str, settings) -> SessionState:
        """GET /v1/sessions/{id} with the service key and hydrate.

        On a mid-call worker restart, also replay
        GET /v1/sessions/{id}/transcript into the chat context as tagged turns.

        The replay will not be a byte-perfect reconstruction of the prior LLM
        context, and that is fine -- the transcript is the durable artifact,
        the context is a cache.
        """
        client = httpx.AsyncClient(
            base_url=settings.backend_url.rstrip("/"),
            headers={"X-Service-Key": settings.service_api_key},
            timeout=30.0,
        )
        try:
            r = await client.get(f"/v1/sessions/{session_id}")
            r.raise_for_status()
            data = r.json()
        except httpx.HTTPError as exc:
            raise StateLoadError(f"Failed to load session {session_id}: {exc}") from exc

        participants = data.get("participants", [])
        support_identity = next(
            (p["identity"] for p in participants if p.get("role") == "support"),
            None,
        )
        caller_identity = data.get("caller_identity") or next(
            (p["identity"] for p in participants if p.get("role") == "caller"),
            None,
        )
        if not caller_identity:
            raise StateLoadError(f"Session {session_id} has no caller identity")

        mode = AgentMode(data.get("agent_mode", "SOLO"))
        state = cls(
            session_id=session_id,
            caller_identity=caller_identity,
            support_identity=support_identity,
            mode=mode,
            ai_enabled=data.get("ai_enabled", True),
            metadata_version=data.get("metadata_version", 0),
            recording_allowed=data.get("recording_allowed", False),
            _http=client,
        )
        if alerted := data.get("support_alerted_at"):
            state.support_alerted_at = datetime.fromisoformat(alerted)
        state.set_started(data.get("started_at"))
        await state._replay_transcript(settings)
        return state

    async def _replay_transcript(self, settings) -> None:
        """Fetch prior finals and reconstruct a read-only chat context.

        No problem here may keep the agent out of the call: without the old
        words, it starts with an empty context.
        """
        # Not at the top: both modules import this one.
        from .prompts import is_direct_address
        from .replay import build_context

        if self._http is None:
            return
        try:
            r = await self._http.get(
                f"/v1/sessions/{self.session_id}/transcript",
                params={"since_ms": 0, "limit": 1000},
            )
            r.raise_for_status()
            rows = r.json().get("utterances", [])
            self.resumed = any(row["role"] == "agent" for row in rows)
            wake = getattr(settings, "wake_phrases", ())
            self.chat_context = build_context(
                rows, addressed=lambda text: is_direct_address(text, wake_phrases=wake)
            )
        except Exception as exc:  # noqa: BLE001 -- see above
            logger.error("old transcript not used: %s", type(exc).__name__)

    def set_started(self, value: str | None) -> None:
        """``started_at`` of a session response. Written once, never changed."""
        if self.started_at is None and value:
            self.started_at = datetime.fromisoformat(value)

    def watch_start(self) -> None:
        """Ask the backend for ``started_at`` until it is known."""
        if self.started_at is None and self._start_task is None:
            self._start_task = asyncio.create_task(self._poll_start())

    async def _poll_start(self) -> None:
        while self.started_at is None and self._http is not None:
            try:
                r = await self._http.get(f"/v1/sessions/{self.session_id}", timeout=10.0)
                r.raise_for_status()
                self.set_started(r.json().get("started_at"))
            except Exception as exc:  # noqa: BLE001 -- the next round tries again
                logger.warning("session start not read: %s", type(exc).__name__)
            if self.started_at is None:
                await asyncio.sleep(START_POLL_SECONDS)

    async def stop_watch(self) -> None:
        if self._start_task is not None:
            self._start_task.cancel()

    def offset_ms(self, at: datetime) -> int:
        """Milliseconds from the session start to ``at``."""
        zero = self.started_at or self.loaded_at
        return max(0, int((at - zero).total_seconds() * 1000))

    def now_offset_ms(self) -> int:
        """Milliseconds since session start."""
        return self.offset_ms(datetime.now(UTC))

    @property
    def support_unverified(self) -> bool:
        return (self.support_identity or "").startswith(UNVERIFIED_SUPPORT_PREFIX)

    async def end_call(self) -> None:
        """POST /v1/sessions/{id}/end: closes the room for everyone."""
        if self._http is None:
            raise RuntimeError("no backend connection")
        r = await self._http.post(f"/v1/sessions/{self.session_id}/end", timeout=10.0)
        r.raise_for_status()

    async def beat(self, identity: str) -> dict:
        """POST /v1/sessions/{id}/agent/heartbeat."""
        if self._http is None:
            raise RuntimeError("no backend connection")
        r = await self._http.post(
            f"/v1/sessions/{self.session_id}/agent/heartbeat",
            json={"identity": identity},
            timeout=2.0,
        )
        r.raise_for_status()
        return r.json()

    async def request_support(self) -> dict:
        """POST /v1/sessions/{id}/support-request: the caller asks for a person."""
        if self._http is None:
            raise RuntimeError("no backend connection")
        r = await self._http.post(
            f"/v1/sessions/{self.session_id}/support-request", timeout=15.0
        )
        r.raise_for_status()
        return r.json()

    async def request_appointment(self, body: dict) -> None:
        """POST /v1/sessions/{id}/appointment: a person at another time (#2909)."""
        if self._http is None:
            raise RuntimeError("no backend connection")
        r = await self._http.post(
            f"/v1/sessions/{self.session_id}/appointment", json=body, timeout=5.0
        )
        r.raise_for_status()

    async def report_mode(self) -> None:
        """POST /v1/sessions/{id}/agent/mode."""
        if self._http is None:
            return
        try:
            r = await self._http.post(
                f"/v1/sessions/{self.session_id}/agent/mode",
                json={"mode": self.mode.value},
            )
            r.raise_for_status()
            data = r.json()
            self.metadata_version = max(
                self.metadata_version,
                data.get("metadata_version", self.metadata_version),
            )
        except httpx.HTTPError:
            # The agent keeps working; the heartbeat will reconcile.
            pass
