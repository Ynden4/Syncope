"""playlist delete action kind

Revision ID: 0013
Revises: 0012
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0013"
down_revision: str | None = "0012"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_CHECK = "ck_full_sync_actions_kind_valid"
_OLD_KINDS = (
    "kind IN ('catalog_copy', 'playlist_write', 'audio_unlink', 'playlist_purge', "
    "'catalog_ingest', 'catalog_delete', 'database_commit')"
)
_NEW_KINDS = (
    "kind IN ('catalog_copy', 'playlist_write', 'audio_unlink', 'playlist_purge', "
    "'playlist_delete', 'catalog_ingest', 'catalog_delete', 'database_commit')"
)


def _replace_kind_check(expression: str) -> None:
    with op.batch_alter_table("full_sync_actions", schema=None) as batch_op:
        batch_op.drop_constraint(_CHECK, type_="check")
        batch_op.create_check_constraint(_CHECK, expression)


def _check_foreign_keys(context: str) -> None:
    violations = op.get_bind().execute(sa.text("PRAGMA foreign_key_check")).fetchall()
    if violations:
        raise RuntimeError(f"foreign key violations after playlist delete migration {context}: {violations!r}")


def upgrade() -> None:
    _replace_kind_check(_NEW_KINDS)
    _check_foreign_keys("upgrade")


def downgrade() -> None:
    # The old constraint cannot represent playlist-delete ledger rows created
    # by this revision; drop those rows before rebuilding the table.
    op.execute(sa.text("DELETE FROM full_sync_actions WHERE kind = 'playlist_delete'"))
    _replace_kind_check(_OLD_KINDS)
    _check_foreign_keys("downgrade")
