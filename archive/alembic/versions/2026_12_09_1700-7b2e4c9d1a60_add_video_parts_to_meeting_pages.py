"""add video_parts to meeting_pages

Revision ID: 7b2e4c9d1a60
Revises: 059f7f323f16
Create Date: 2026-12-09 17:00:00

A meeting recorded as several video files gets the list of files, so the
meeting page can play them in order and deep links past the first file
work (see MeetingPage.video_parts). One nullable column: existing rows
stay NULL, which means an ordinary one-file page.

"""

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = "7b2e4c9d1a60"
down_revision: Union[str, Sequence[str], None] = "059f7f323f16"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Upgrade schema."""
    op.add_column("meeting_pages", sa.Column("video_parts", sa.JSON(), nullable=True))


def downgrade() -> None:
    """Downgrade schema."""
    op.drop_column("meeting_pages", "video_parts")
