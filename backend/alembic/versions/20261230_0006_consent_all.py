"""consent from every person, also in open calls; version on recordings (#2619)"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "20261230_0006_consent_all"
down_revision: str | None = "20261227_0005_rec_participant"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    # Every existing row is a caller's answer; the default also keeps an older
    # backend working after a rollback of the code only.
    op.add_column(
        "consent_events", sa.Column("role", sa.Text(), nullable=False, server_default="caller")
    )
    op.add_column("consent_events", sa.Column("call_id", sa.Text()))
    op.add_column("consent_events", sa.Column("identity", sa.Text()))
    op.add_column("consent_events", sa.Column("display_name", sa.Text()))
    op.alter_column("consent_events", "session_id", nullable=True)
    op.create_check_constraint(
        "ck_consent_events_target",
        "consent_events",
        "session_id IS NOT NULL OR call_id IS NOT NULL",
    )
    op.create_index("ix_consent_events_session", "consent_events", ["session_id", "role"])
    op.create_index("ix_consent_events_call", "consent_events", ["call_id", "identity"])

    op.add_column("recordings", sa.Column("consent_text_version", sa.Text()))
    op.execute(
        "UPDATE recordings r SET consent_text_version = ("
        " SELECT c.consent_text_version FROM consent_events c"
        " WHERE c.session_id = r.session_id AND c.accepted ORDER BY c.id DESC LIMIT 1)"
    )


def downgrade() -> None:
    op.drop_column("recordings", "consent_text_version")
    op.drop_index("ix_consent_events_call", "consent_events")
    op.drop_index("ix_consent_events_session", "consent_events")
    op.drop_constraint("ck_consent_events_target", "consent_events")
    # The old table holds only the answers of support callers.
    op.execute("DELETE FROM consent_events WHERE session_id IS NULL OR role <> 'caller'")
    op.alter_column("consent_events", "session_id", nullable=False)
    for column in ("display_name", "identity", "call_id", "role"):
        op.drop_column("consent_events", column)
