"""Times from a request."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Annotated

from pydantic import AfterValidator, AwareDatetime


def utc(when: datetime) -> datetime:
    """A time without a zone is UTC."""
    return when if when.tzinfo else when.replace(tzinfo=UTC)


def _sane(when: datetime) -> datetime:
    """Dates at the ends of the calendar do not fit into Postgres or another time zone."""
    if not 2000 <= when.year <= 2100:
        raise ValueError("the year must be from 2000 to 2100")
    return utc(when)


Moment = Annotated[datetime, AfterValidator(_sane)]
AwareMoment = Annotated[AwareDatetime, AfterValidator(_sane)]
