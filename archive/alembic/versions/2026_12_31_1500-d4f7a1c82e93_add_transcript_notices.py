"""add transcript_notices table

Revision ID: d4f7a1c82e93
Revises: 7b2e4c9d1a60
Create Date: 2026-12-31 15:00:00.000000

"""

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = "d4f7a1c82e93"
down_revision: Union[str, Sequence[str], None] = "7b2e4c9d1a60"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """WO-2093: readers waiting for an email about a YouTube or Vimeo
    meeting's transcript. See archive/db/models.py's TranscriptNotice. A
    brand-new table, so nothing already running reads it."""
    op.create_table(
        "transcript_notices",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column(
            "request_id",
            sa.Integer(),
            sa.ForeignKey("youtube_audio_requests.id"),
            nullable=False,
        ),
        sa.Column("email", sa.String(length=255), nullable=False),
        sa.Column("confirmation_token", sa.String(length=64), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
        sa.Column("confirmed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("notified_at", sa.DateTime(timezone=True), nullable=True),
        sa.UniqueConstraint("request_id", "email", name="uq_transcript_notice"),
    )
    op.create_index(
        op.f("ix_transcript_notices_request_id"), "transcript_notices", ["request_id"]
    )
    op.create_index(
        op.f("ix_transcript_notices_confirmation_token"),
        "transcript_notices",
        ["confirmation_token"],
    )


def downgrade() -> None:
    op.drop_index(
        op.f("ix_transcript_notices_confirmation_token"),
        table_name="transcript_notices",
    )
    op.drop_index(
        op.f("ix_transcript_notices_request_id"), table_name="transcript_notices"
    )
    op.drop_table("transcript_notices")
