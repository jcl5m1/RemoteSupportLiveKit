"""Access log for stored media (#2628).

The entry is written before the links or the text go out. A database error stops
the request, so there is no access without an entry. No private content.
"""

from __future__ import annotations

import logging

from ..db import AsyncSessionLocal
from ..models import MediaAccess

logger = logging.getLogger("remote-support-backend")


async def record(viewer: str, kind: str, target: str, items: int) -> None:
    async with AsyncSessionLocal() as db:
        db.add(MediaAccess(viewer=viewer, kind=kind, target=target, items=items))
        await db.commit()
    logger.info("media access kind=%s target=%s items=%d", kind, target, items)
