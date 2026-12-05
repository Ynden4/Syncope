"""catalog sync task-kind rename

Revision ID: 0011
Revises: 0010
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0011"
down_revision: str | None = "0010"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_KIND_CHECK = "ck_task_journal_kind_valid"
_LEGACY_TO_CATALOG = (("sync_plan", "catalog_sync_plan"), ("sync_apply", "catalog_sync_apply"))
_OLD_KINDS = (
    "kind IN ('device_scan', 'catalog_scan', 'playlist_scan', 'matching', 'sync_plan', 'sync_apply', "
    "'playlist_discover', 'playlist_sync_plan', 'playlist_sync_apply')"
)
_NEW_KINDS = (
    "kind IN ('device_scan', 'catalog_scan', 'playlist_scan', 'matching', "
    "'catalog_sync_plan', 'catalog_sync_apply', "
    "'playlist_discover', 'playlist_sync_plan', 'playlist_sync_apply')"
)

_EVENT_COLUMNS = "id, task_id, sequence, timestamp, event_type, payload"
_SYNC_PLAN_COLUMNS = "plan_id, plan_task_id, artifact, artifact_sha256, apply_task_id"
_SYNC_STEP_COLUMNS = "plan_id, action_index, state, code, observation"
_PLAYLIST_PLAN_COLUMNS = "plan_id, plan_task_id, artifact, artifact_sha256, apply_task_id"
_PLAYLIST_STEP_COLUMNS = "plan_id, action_index, state, code, backup, backup_sha256, observation"
_AUDIO_GUARD_COLUMNS = "plan_id, action_index, device_id, path, physical_key, size, modified_at, sha256, track_id"
_DUPLICATE_COLUMNS = "plan_id, device_id, kept_position, duplicate_position, evidence, removed"
_ISSUE_COLUMNS = "plan_id, code, device_id, line, blocking"
_SCAN_REPORT_COLUMNS = "task_id, proposal_json, score_bps, matched_by, status"

_CHILDREN: tuple[tuple[str, str], ...] = (
    ("task_journal_events", _EVENT_COLUMNS),
    ("sync_steps", _SYNC_STEP_COLUMNS),
    ("sync_plans", _SYNC_PLAN_COLUMNS),
    ("playlist_sync_steps", _PLAYLIST_STEP_COLUMNS),
    ("playlist_sync_audio_guards", _AUDIO_GUARD_COLUMNS),
    ("playlist_sync_duplicates", _DUPLICATE_COLUMNS),
    ("playlist_sync_issues", _ISSUE_COLUMNS),
    ("playlist_sync_plans", _PLAYLIST_PLAN_COLUMNS),
    ("playlist_scan_reports", _SCAN_REPORT_COLUMNS),
)


def _backup_existing_children() -> None:
    for table, _columns in _CHILDREN:
        op.execute(sa.text(f"CREATE TABLE _syncope_{table}_backup_0011 AS SELECT * FROM {table}"))


def _restore_existing_children() -> None:
    for table, columns in reversed(_CHILDREN):
        op.execute(sa.text(f"DELETE FROM {table}"))
        op.execute(sa.text(f"INSERT INTO {table} ({columns}) SELECT {columns} FROM _syncope_{table}_backup_0011"))
        op.execute(sa.text(f"DROP TABLE _syncope_{table}_backup_0011"))


def _drop_kind_check() -> None:
    with op.batch_alter_table("task_journal", schema=None) as batch_op:
        batch_op.drop_constraint(_KIND_CHECK, type_="check")


def _create_kind_check(expression: str) -> None:
    with op.batch_alter_table("task_journal", schema=None) as batch_op:
        batch_op.create_check_constraint(_KIND_CHECK, expression)


def _rename_kinds(mapping: tuple[tuple[str, str], ...]) -> None:
    connection = op.get_bind()
    for source, target in mapping:
        connection.execute(
            sa.text("UPDATE task_journal SET kind = :target WHERE kind = :source"),
            {"source": source, "target": target},
        )


def _check_foreign_keys(context: str) -> None:
    violations = op.get_bind().execute(sa.text("PRAGMA foreign_key_check")).fetchall()
    if violations:
        raise RuntimeError(f"foreign key violations after catalog sync rename {context}: {violations!r}")


def upgrade() -> None:
    _backup_existing_children()
    _drop_kind_check()
    _rename_kinds(_LEGACY_TO_CATALOG)
    _create_kind_check(_NEW_KINDS)
    _restore_existing_children()
    _check_foreign_keys("upgrade")


def downgrade() -> None:
    _backup_existing_children()
    _drop_kind_check()
    _rename_kinds(tuple((new, old) for old, new in _LEGACY_TO_CATALOG))
    _create_kind_check(_OLD_KINDS)
    _restore_existing_children()
    _check_foreign_keys("downgrade")
