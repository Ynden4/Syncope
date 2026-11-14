"""task journal and journal events

Revision ID: 0002
Revises: 0001
Create Date: 2026-11-12

Adds the durable application task journal (ADR-0026). Existing track/playlist
tables are not touched; downgrade drops only the journal tables.
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0002"
down_revision: str | None = "0001"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "task_journal",
        sa.Column("task_id", sa.Text(), nullable=False),
        sa.Column("kind", sa.Text(), nullable=False),
        sa.Column("device_id", sa.Text(), nullable=False),
        sa.Column("state", sa.Text(), nullable=False),
        sa.Column("version", sa.Integer(), nullable=False),
        sa.Column("payload_version", sa.Integer(), nullable=False),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("started_at", sa.DateTime(), nullable=True),
        sa.Column("finished_at", sa.DateTime(), nullable=True),
        sa.Column("updated_at", sa.DateTime(), nullable=False),
        sa.Column("context", sa.JSON(), nullable=False),
        sa.Column("progress", sa.JSON(), nullable=True),
        sa.Column("summary", sa.JSON(), nullable=True),
        sa.Column("error", sa.JSON(), nullable=True),
        sa.CheckConstraint(
            "state IN ('pending', 'running', 'succeeded', 'failed', 'cancelled', 'interrupted')",
            name=op.f("ck_task_journal_state_valid"),
        ),
        sa.CheckConstraint("version >= 1", name=op.f("ck_task_journal_version_positive")),
        sa.PrimaryKeyConstraint("task_id", name=op.f("pk_task_journal")),
    )
    with op.batch_alter_table("task_journal", schema=None) as batch_op:
        batch_op.create_index("ix_task_journal_created_id", ["created_at", "task_id"], unique=False)
        batch_op.create_index("ix_task_journal_device_created", ["device_id", "created_at"], unique=False)
        batch_op.create_index("ix_task_journal_state", ["state"], unique=False)

    op.create_table(
        "task_journal_events",
        sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
        sa.Column("task_id", sa.Text(), nullable=False),
        sa.Column("sequence", sa.Integer(), nullable=False),
        sa.Column("timestamp", sa.DateTime(), nullable=False),
        sa.Column("event_type", sa.Text(), nullable=False),
        sa.Column("payload", sa.JSON(), nullable=False),
        sa.CheckConstraint("sequence >= 1", name=op.f("ck_task_journal_events_sequence_positive")),
        sa.ForeignKeyConstraint(
            ["task_id"],
            ["task_journal.task_id"],
            name=op.f("fk_task_journal_events_task_id_task_journal"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_task_journal_events")),
    )
    with op.batch_alter_table("task_journal_events", schema=None) as batch_op:
        batch_op.create_index("ix_task_journal_events_task_sequence", ["task_id", "sequence"], unique=True)


def downgrade() -> None:
    with op.batch_alter_table("task_journal_events", schema=None) as batch_op:
        batch_op.drop_index("ix_task_journal_events_task_sequence")

    op.drop_table("task_journal_events")

    with op.batch_alter_table("task_journal", schema=None) as batch_op:
        batch_op.drop_index("ix_task_journal_state")
        batch_op.drop_index("ix_task_journal_device_created")
        batch_op.drop_index("ix_task_journal_created_id")

    op.drop_table("task_journal")
