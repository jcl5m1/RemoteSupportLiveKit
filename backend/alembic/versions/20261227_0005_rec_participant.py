"""recording_kind 'participant': one Participant Egress per person (#2318)"""

from __future__ import annotations

from collections.abc import Sequence

from alembic import op

revision: str = "20261227_0005_rec_participant"
down_revision: str | None = "20261201_0004_rec_created_at"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    # PostgreSQL 12+ allows ADD VALUE inside a transaction. The new value is
    # not used again in this migration, so no autocommit block is needed.
    op.execute("ALTER TYPE recording_kind ADD VALUE IF NOT EXISTS 'participant'")


def downgrade() -> None:
    # PostgreSQL cannot drop an enum value. Rebuild the type without it.
    # Rows of kind 'participant' have no equivalent in the old type, so the
    # downgrade deletes them (their media files stay in GCS).
    op.execute("DELETE FROM recordings WHERE kind = 'participant'")
    op.execute("ALTER TYPE recording_kind RENAME TO recording_kind_old")
    op.execute(
        "CREATE TYPE recording_kind AS ENUM ('track_video', 'track_audio', 'room_composite')"
    )
    op.execute(
        "ALTER TABLE recordings ALTER COLUMN kind TYPE recording_kind "
        "USING kind::text::recording_kind"
    )
    op.execute("DROP TYPE recording_kind_old")
