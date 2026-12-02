"""deletion plan journal

Revision ID: 0010
Revises: 0009
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0010"
down_revision: str | None = "0009"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "deletion_plans",
        sa.Column("plan_id", sa.Text(), primary_key=True),
        sa.Column("artifact", sa.Text(), nullable=False),
        sa.Column("digest", sa.Text(), nullable=False),
        sa.Column("started", sa.Integer(), nullable=False, server_default="0"),
        sa.CheckConstraint("started IN (0,1)", name="started_valid"),
        sa.CheckConstraint("length(plan_id) = 32", name="plan_id_length"),
        sa.CheckConstraint("length(digest) = 64", name="digest_length"),
    )
    op.create_table(
        "deletion_steps",
        sa.Column(
            "plan_id",
            sa.Text(),
            sa.ForeignKey("deletion_plans.plan_id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("step_index", sa.Integer(), nullable=False),
        sa.Column("state", sa.Text(), nullable=False),
        sa.Column("code", sa.Text(), nullable=True),
        sa.PrimaryKeyConstraint("plan_id", "step_index"),
        sa.CheckConstraint("step_index >= 0", name="step_index_nonnegative"),
        sa.CheckConstraint(
            "state IN ('pending', 'running', 'done', 'failed', 'uncertain')",
            name="state_valid",
        ),
    )


def downgrade() -> None:
    op.drop_table("deletion_steps")
    op.drop_table("deletion_plans")
