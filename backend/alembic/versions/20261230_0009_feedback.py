"""session_feedback, and the caller's app version on sessions (#2617)"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision: str = "20261230_0009_feedback"
down_revision: str | None = "20261230_0008_agent_voice"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("sessions", sa.Column("app_version", sa.Text()))
    op.add_column("sessions", sa.Column("app_platform", sa.Text()))
    op.create_table(
        "session_feedback",
        sa.Column("id", sa.BigInteger(), primary_key=True, autoincrement=True),
        sa.Column(
            "session_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("sessions.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("client_feedback_id", sa.Text(), nullable=False),
        sa.Column("comment", sa.Text(), nullable=False),
        sa.Column("status", sa.Text(), nullable=False),
        sa.Column("start_ms", sa.BigInteger(), nullable=False),
        sa.Column("end_ms", sa.BigInteger()),
        sa.Column("occurred_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("last_question", sa.Text()),
        sa.Column("last_answer", sa.Text()),
        sa.Column("agent_mode", sa.Text()),
        sa.Column("ai_enabled", sa.Boolean()),
        sa.Column("consent_text_version", sa.Text()),
        sa.Column(
            "training_allowed", sa.Boolean(), nullable=False, server_default=sa.text("false")
        ),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()
        ),
    )
    op.create_index(
        "ux_session_feedback_id",
        "session_feedback",
        ["session_id", "client_feedback_id"],
        unique=True,
    )
    op.create_index("ix_session_feedback_time", "session_feedback", ["occurred_at"])


def downgrade() -> None:
    op.drop_table("session_feedback")
    op.drop_column("sessions", "app_platform")
    op.drop_column("sessions", "app_version")
