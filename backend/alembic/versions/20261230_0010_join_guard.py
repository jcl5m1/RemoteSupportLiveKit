"""join without sign-in: names, single-use codes, wrong-try counts (#2624)"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "20261230_0010_join_guard"
down_revision: str | None = "20261230_0009_feedback"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("sessions", sa.Column("caller_name", sa.Text()))
    op.add_column("sessions", sa.Column("join_code_used_at", sa.DateTime(timezone=True)))
    op.add_column("sessions", sa.Column("support_token_hash", sa.Text()))
    op.add_column("session_participants", sa.Column("verified", sa.Boolean()))
    # Until now, every supporter had to sign in.
    op.execute("UPDATE session_participants SET verified = true WHERE role = 'support'")

    op.create_table(
        "join_failures",
        sa.Column("id", sa.BigInteger(), primary_key=True, autoincrement=True),
        sa.Column("address", sa.Text(), nullable=False),
        sa.Column("signed_in", sa.Boolean(), nullable=False),
        sa.Column("occurred_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_index("ix_join_failures_time", "join_failures", ["occurred_at", "address"])
    op.create_table(
        "join_alarms",
        sa.Column("id", sa.BigInteger(), primary_key=True, autoincrement=True),
        sa.Column("raised_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("wrong_tries", sa.Integer(), nullable=False),
        sa.Column("cleared_at", sa.DateTime(timezone=True)),
    )


def downgrade() -> None:
    op.drop_table("join_alarms")
    op.drop_index("ix_join_failures_time", "join_failures")
    op.drop_table("join_failures")
    op.drop_column("session_participants", "verified")
    for column in ("support_token_hash", "join_code_used_at", "caller_name"):
        op.drop_column("sessions", column)
