"""recording_kind: add 'agent_voice', the agent's own voice (#2632)"""

from __future__ import annotations

from collections.abc import Sequence

from alembic import op

revision: str = "20261230_0008_agent_voice"
down_revision: str | None = "20261230_0007_media_access"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    # PostgreSQL 12+ allows ADD VALUE inside a transaction; the new value is not
    # used in this migration.
    op.execute("ALTER TYPE recording_kind ADD VALUE IF NOT EXISTS 'agent_voice'")


def downgrade() -> None:
    # PostgreSQL cannot drop an enum value. The old code cannot read these rows,
    # so they go; the files stay in GCS until the lifecycle rule deletes them.
    op.execute("DELETE FROM recordings WHERE kind = 'agent_voice'")
