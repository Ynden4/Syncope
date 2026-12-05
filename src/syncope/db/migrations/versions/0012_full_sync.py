"""durable full-sync run ledger

Revision ID: 0012
Revises: 0011
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0012"
down_revision: str | None = "0011"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_KIND_CHECK = "ck_task_journal_kind_valid"
_OLD_KINDS = (
    "kind IN ('device_scan', 'catalog_scan', 'playlist_scan', 'matching', "
    "'catalog_sync_plan', 'catalog_sync_apply', "
    "'playlist_discover', 'playlist_sync_plan', 'playlist_sync_apply')"
)
_NEW_KINDS = (
    "kind IN ('device_scan', 'catalog_scan', 'playlist_scan', 'matching', "
    "'catalog_sync_plan', 'catalog_sync_apply', "
    "'playlist_discover', 'playlist_sync_plan', 'playlist_sync_apply', 'full_sync')"
)

_CHILDREN: tuple[tuple[str, str], ...] = (
    ("task_journal_events", "id, task_id, sequence, timestamp, event_type, payload"),
    ("sync_steps", "plan_id, action_index, state, code, observation"),
    ("sync_plans", "plan_id, plan_task_id, artifact, artifact_sha256, apply_task_id"),
    ("playlist_sync_steps", "plan_id, action_index, state, code, backup, backup_sha256, observation"),
    (
        "playlist_sync_audio_guards",
        "plan_id, action_index, device_id, path, physical_key, size, modified_at, sha256, track_id",
    ),
    ("playlist_sync_duplicates", "plan_id, device_id, kept_position, duplicate_position, evidence, removed"),
    ("playlist_sync_issues", "plan_id, code, device_id, line, blocking"),
    ("playlist_sync_plans", "plan_id, plan_task_id, artifact, artifact_sha256, apply_task_id"),
    ("playlist_scan_reports", "task_id, proposal_json, score_bps, matched_by, status"),
)


def _backup_children() -> None:
    for table, _columns in _CHILDREN:
        op.execute(sa.text(f"CREATE TABLE _syncope_{table}_backup_0012 AS SELECT * FROM {table}"))


def _restore_children() -> None:
    for table, columns in reversed(_CHILDREN):
        op.execute(sa.text(f"DELETE FROM {table}"))
        op.execute(sa.text(f"INSERT INTO {table} ({columns}) SELECT {columns} FROM _syncope_{table}_backup_0012"))
        op.execute(sa.text(f"DROP TABLE _syncope_{table}_backup_0012"))


def _replace_kind_check(expression: str) -> None:
    with op.batch_alter_table("task_journal", schema=None) as batch_op:
        batch_op.drop_constraint(_KIND_CHECK, type_="check")
        batch_op.create_check_constraint(_KIND_CHECK, expression)


def _check_foreign_keys(context: str) -> None:
    violations = op.get_bind().execute(sa.text("PRAGMA foreign_key_check")).fetchall()
    if violations:
        raise RuntimeError(f"foreign key violations after full-sync migration {context}: {violations!r}")


def upgrade() -> None:
    _backup_children()
    _replace_kind_check(_NEW_KINDS)
    _restore_children()
    op.create_table(
        "full_sync_runs",
        sa.Column("task_id", sa.Text(), sa.ForeignKey("task_journal.task_id", ondelete="CASCADE"), primary_key=True),
        sa.Column(
            "catalog_plan_id",
            sa.Text(),
            sa.ForeignKey("sync_plans.plan_id", ondelete="RESTRICT"),
            nullable=False,
        ),
        sa.Column(
            "playlist_plan_id",
            sa.Text(),
            sa.ForeignKey("playlist_sync_plans.plan_id", ondelete="RESTRICT"),
            nullable=False,
        ),
        sa.Column("deletion_plan_json", sa.Text(), nullable=False),
        sa.Column("deletion_plan_digest", sa.Text(), nullable=False),
        sa.Column("payload_version", sa.Integer(), nullable=False, server_default="1"),
        sa.Column("phase", sa.Text(), nullable=False, server_default="catalog_copy"),
        sa.Column("warnings_json", sa.Text(), nullable=False, server_default="[]"),
        sa.Column("complete", sa.Boolean(), nullable=False, server_default="0"),
        sa.Column("requires_new_plan", sa.Boolean(), nullable=False, server_default="0"),
        sa.Column("state", sa.Text(), nullable=False, server_default="planned"),
        sa.Column("error_code", sa.Text(), nullable=True),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("updated_at", sa.DateTime(), nullable=False),
        sa.CheckConstraint("length(deletion_plan_digest) = 64", name="ck_full_sync_runs_deletion_digest"),
        sa.CheckConstraint("payload_version = 1", name="ck_full_sync_runs_payload_version"),
        sa.CheckConstraint(
            "state IN ('planned', 'running', 'succeeded', 'failed', 'cancelled', 'interrupted')",
            name="ck_full_sync_runs_state_valid",
        ),
        sa.CheckConstraint(
            "phase IN ('catalog_copy', 'playlist_write', 'omni_delete', 'database_cleanup', 'complete')",
            name="ck_full_sync_runs_phase_valid",
        ),
        sa.CheckConstraint("complete IN (0, 1)", name="ck_full_sync_runs_complete_boolean"),
        sa.CheckConstraint("requires_new_plan IN (0, 1)", name="ck_full_sync_runs_requires_plan_boolean"),
    )
    op.create_index("ix_full_sync_runs_state", "full_sync_runs", ["state"])
    op.create_table(
        "full_sync_actions",
        sa.Column(
            "task_id",
            sa.Text(),
            sa.ForeignKey("full_sync_runs.task_id", ondelete="CASCADE"),
            primary_key=True,
        ),
        sa.Column("action_index", sa.Integer(), primary_key=True),
        sa.Column("phase", sa.Text(), primary_key=True, nullable=False),
        sa.Column("kind", sa.Text(), primary_key=True, nullable=False),
        sa.Column("subplan_index", sa.Integer(), nullable=False),
        sa.Column("state", sa.Text(), nullable=False, server_default="pending"),
        sa.Column("code", sa.Text(), nullable=True),
        sa.Column("observation", sa.Text(), nullable=True),
        sa.Column("device_id", sa.Text(), nullable=True),
        sa.Column("path", sa.Text(), nullable=True),
        sa.Column("target_track_id", sa.Text(), nullable=True),
        sa.Column("updated_at", sa.DateTime(), nullable=False),
        sa.CheckConstraint("action_index >= 0", name="ck_full_sync_actions_index_nonnegative"),
        sa.CheckConstraint("subplan_index >= 0", name="ck_full_sync_actions_subplan_nonnegative"),
        sa.CheckConstraint(
            "phase IN ('catalog_copy', 'playlist_write', 'omni_delete', 'database_cleanup')",
            name="ck_full_sync_actions_phase_valid",
        ),
        sa.CheckConstraint(
            "kind IN ('catalog_copy', 'playlist_write', 'audio_unlink', 'playlist_purge', "
            "'catalog_ingest', 'catalog_delete', 'database_commit')",
            name="ck_full_sync_actions_kind_valid",
        ),
        sa.CheckConstraint(
            "state IN ('pending', 'running', 'done', 'failed', 'uncertain')",
            name="ck_full_sync_actions_state_valid",
        ),
    )
    op.create_index("ix_full_sync_actions_task_state", "full_sync_actions", ["task_id", "state"])
    op.create_index(
        "uq_full_sync_action_subplan",
        "full_sync_actions",
        ["task_id", "kind", "subplan_index"],
        unique=True,
    )
    _check_foreign_keys("upgrade")


def downgrade() -> None:
    op.drop_index("uq_full_sync_action_subplan", table_name="full_sync_actions")
    op.drop_index("ix_full_sync_actions_task_state", table_name="full_sync_actions")
    op.drop_table("full_sync_actions")
    op.drop_index("ix_full_sync_runs_state", table_name="full_sync_runs")
    op.drop_table("full_sync_runs")
    _backup_children()
    _replace_kind_check(_OLD_KINDS)
    _restore_children()
    _check_foreign_keys("downgrade")
