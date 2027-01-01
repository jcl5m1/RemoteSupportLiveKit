"""The caller accepts or refuses the responsibility for a risky question (#2906, #2907).

A permanent record of the call in ``agent_events``, with the exact words. It is deleted
only with the transcript of the call.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime

from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from .. import schemas
from ..models import AgentEvent

ACCEPTED = "responsibility_accepted"
DECLINED = "responsibility_declined"
EVENT_TYPES = (ACCEPTED, DECLINED)


async def store(db: AsyncSession, session_id: uuid.UUID, body: schemas.ResponsibilityIn) -> bool:
    """False: the record was there already. The first one stays as it is."""
    result = await db.execute(
        insert(AgentEvent)
        .values(
            session_id=session_id,
            event_type=ACCEPTED if body.accepted else DECLINED,
            actor="agent",
            payload={
                **body.model_dump(mode="json"),
                "received_at": datetime.now(UTC).isoformat(),
            },
            occurred_at=body.occurred_at,
        )
        .on_conflict_do_nothing()
        .returning(AgentEvent.id)
    )
    return result.scalar_one_or_none() is not None
