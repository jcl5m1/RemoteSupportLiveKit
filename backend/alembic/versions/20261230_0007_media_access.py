"""media_access: who opened recordings, photos and transcripts (#2628)"""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "20261230_0007_media_access"
down_revision: str | None = "20261230_0006_failures"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "media_access",
        sa.Column("id", sa.BigInteger(), primary_key=True, autoincrement=True),
        sa.Column(
            "accessed_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()
        ),
        sa.Column("viewer", sa.Text(), nullable=False),
        sa.Column("kind", sa.Text(), nullable=False),
        sa.Column("target", sa.Text(), nullable=False),
        sa.Column("items", sa.Integer(), nullable=False),
    )
    op.create_index("ix_media_access_target", "media_access", ["target", "accessed_at"])


def downgrade() -> None:
    op.drop_table("media_access")
