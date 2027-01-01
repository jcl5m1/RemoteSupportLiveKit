"""Access log for stored media (#2628).

The entry is written before the links or the text go out. A database error stops
the request, so there is no access without an entry. No private content.
"""

from __future__ import annotations

import logging
import uuid
from collections.abc import Mapping

from ..db import AsyncSessionLocal
from ..models import MediaAccess

logger = logging.getLogger("remote-support-backend")


async def record(viewer: str, kind: str, target: str, items: int) -> None:
    async with AsyncSessionLocal() as db:
        db.add(MediaAccess(viewer=viewer, kind=kind, target=target, items=items))
        await db.commit()
    logger.info("media access kind=%s target=%s items=%d", kind, target, items)


async def record_sessions(viewer: str, kind: str, items: Mapping[uuid.UUID, int]) -> None:
    """One entry for each session of a list, in one transaction."""
    async with AsyncSessionLocal() as db:
        db.add_all(
            MediaAccess(viewer=viewer, kind=kind, target=f"session/{session_id}", items=n)
            for session_id, n in items.items()
        )
        await db.commit()
    logger.info("media access kind=%s sessions=%d items=%d", kind, len(items), sum(items.values()))
