"""catalog raw tags column

Revision ID: 0004
Revises: 0003
Create Date: 2026-11-19

Adds the nullable `tracks.raw_tags` JSON column for the lenient catalog tag
mode (ADR-0028). Legacy `NULL` values map to an empty raw-tag tuple; nothing is
synthesized. Downgrade drops only the new column.
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0004"
down_revision: str | None = "0003"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    with op.batch_alter_table("tracks", schema=None) as batch_op:
        batch_op.add_column(sa.Column("raw_tags", sa.Text(), nullable=True))


def downgrade() -> None:
    with op.batch_alter_table("tracks", schema=None) as batch_op:
        batch_op.drop_column("raw_tags")
