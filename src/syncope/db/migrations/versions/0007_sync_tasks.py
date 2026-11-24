"""sync dry-plan and apply task kinds

Revision ID: 0007
Revises: 0006
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0007"
down_revision: str | None = "0006"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_KIND_CHECK = "ck_task_journal_kind_valid"
_BACKUP = "_syncope_task_journal_events_backup_0007"
_NEW_KINDS = "kind IN ('device_scan', 'catalog_scan', 'playlist_scan', 'matching', 'sync_plan', 'sync_apply')"
_OLD_KINDS = "kind IN ('device_scan', 'catalog_scan', 'playlist_scan', 'matching')"


def _backup_events() -> None:
    op.execute(sa.text(f"CREATE TABLE {_BACKUP} AS SELECT * FROM task_journal_events"))


def _restore_events() -> None:
    op.execute(sa.text("DELETE FROM task_journal_events"))
    op.execute(
        sa.text(
            f"INSERT INTO task_journal_events (id, task_id, sequence, timestamp, event_type, payload) "
            f"SELECT id, task_id, sequence, timestamp, event_type, payload FROM {_BACKUP}"
        )
    )
    op.execute(sa.text(f"DROP TABLE {_BACKUP}"))


def _replace_kind_check(expression: str) -> None:
    with op.batch_alter_table("task_journal", schema=None) as batch_op:
        batch_op.drop_constraint(_KIND_CHECK, type_="check")
        batch_op.create_check_constraint(_KIND_CHECK, expression)


def upgrade() -> None:
    _backup_events()
    _replace_kind_check(_NEW_KINDS)
    _restore_events()


def downgrade() -> None:
    connection = op.get_bind()
    connection.execute(
        sa.text(
            "DELETE FROM task_journal_events WHERE task_id IN "
            "(SELECT task_id FROM task_journal WHERE kind IN ('sync_plan', 'sync_apply'))"
        )
    )
    connection.execute(sa.text("DELETE FROM task_journal WHERE kind IN ('sync_plan', 'sync_apply')"))
    _backup_events()
    _replace_kind_check(_OLD_KINDS)
    _restore_events()
