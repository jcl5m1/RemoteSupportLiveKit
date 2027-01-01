"""agent_events: a repeated record from the agent is stored one time (#2907)"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "20270101_0012_client_event_id"
down_revision: str | None = "20261230_0011_support_requests"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    # The other events have no client_event_id. NULL values are never equal.
    op.create_index(
        "ux_agent_events_client_event",
        "agent_events",
        ["session_id", sa.text("(payload ->> 'client_event_id')")],
        unique=True,
    )


def downgrade() -> None:
    op.drop_index("ux_agent_events_client_event", table_name="agent_events")
