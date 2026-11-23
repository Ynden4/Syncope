"""matching task kind

Revision ID: 0006
Revises: 0005
Create Date: 2026-11-21

Replaces the named `ck_task_journal_kind_valid` check so that `matching`
history can be stored. Events are backed up before the SQLite table rebuild and
restored with their original ids/sequences. Downgrade removes only matching
rows/events and restores the previous check.
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0006"
down_revision: str | None = "0005"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_KIND_CHECK = "ck_task_journal_kind_valid"
_BACKUP = "_syncope_task_journal_events_backup_0006"
_NEW_KINDS = "kind IN ('device_scan', 'catalog_scan', 'playlist_scan', 'matching')"
_OLD_KINDS = "kind IN ('device_scan', 'catalog_scan', 'playlist_scan')"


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
            "(SELECT task_id FROM task_journal WHERE kind = 'matching')"
        )
    )
    connection.execute(sa.text("DELETE FROM task_journal WHERE kind = 'matching'"))
    _backup_events()
    _replace_kind_check(_OLD_KINDS)
    _restore_events()
