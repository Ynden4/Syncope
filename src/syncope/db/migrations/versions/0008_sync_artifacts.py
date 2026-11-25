"""durable sync plan ledger

Revision ID: 0008
Revises: 0007
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0008"
down_revision: str | None = "0007"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "sync_plans",
        sa.Column("plan_id", sa.Text(), primary_key=True),
        sa.Column(
            "plan_task_id",
            sa.Text(),
            sa.ForeignKey("task_journal.task_id", ondelete="CASCADE"),
            nullable=False,
            unique=True,
        ),
        sa.Column("artifact", sa.Text(), nullable=False),
        sa.Column("artifact_sha256", sa.Text(), nullable=False),
        sa.Column(
            "apply_task_id",
            sa.Text(),
            sa.ForeignKey("task_journal.task_id", ondelete="RESTRICT"),
            nullable=True,
            unique=True,
        ),
        sa.CheckConstraint(
            "length(artifact_sha256) = 64",
            name="artifact_sha256_length",
        ),
    )
    op.create_table(
        "sync_steps",
        sa.Column(
            "plan_id",
            sa.Text(),
            sa.ForeignKey("sync_plans.plan_id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("action_index", sa.Integer(), nullable=False),
        sa.Column("state", sa.Text(), nullable=False),
        sa.Column("code", sa.Text(), nullable=True),
        sa.Column("observation", sa.Text(), nullable=True),
        sa.PrimaryKeyConstraint("plan_id", "action_index"),
        sa.CheckConstraint("action_index >= 0", name="action_index_nonnegative"),
        sa.CheckConstraint(
            "state IN ('pending', 'running', 'done', 'failed', 'uncertain')",
            name="state_valid",
        ),
        sa.CheckConstraint(
            "observation IS NULL OR observation IN ('absent_now', 'matches_expected', 'divergent', 'unknown')",
            name="observation_valid",
        ),
    )


def downgrade() -> None:
    op.drop_table("sync_steps")
    op.drop_table("sync_plans")
