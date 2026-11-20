"""playlist scan task kind

Revision ID: 0005
Revises: 0004
Create Date: 2026-11-20

Replaces the named `ck_task_journal_kind_valid` check so that
`playlist_scan` history can be stored. No playlist, track or observation
columns are touched.

SQLite implements a check-constraint change by rebuilding the parent
`task_journal` table. `task_journal_events` references it with
`ON DELETE CASCADE`, so the events are copied to a scratch table before the
rebuild and restored afterwards. Downgrade removes only `playlist_scan` rows
and events; imported playlists, tracks and older history remain.
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0005"
down_revision: str | None = "0004"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_KIND_CHECK = "ck_task_journal_kind_valid"
_BACKUP = "_syncope_task_journal_events_backup_0005"
_NEW_KINDS = "kind IN ('device_scan', 'catalog_scan', 'playlist_scan')"
_OLD_KINDS = "kind IN ('device_scan', 'catalog_scan')"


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
            "(SELECT task_id FROM task_journal WHERE kind = 'playlist_scan')"
        )
    )
    connection.execute(sa.text("DELETE FROM task_journal WHERE kind = 'playlist_scan'"))
    _backup_events()
    _replace_kind_check(_OLD_KINDS)
    _restore_events()
