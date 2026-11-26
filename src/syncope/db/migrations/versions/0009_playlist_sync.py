"""playlist sync ledger and discovery reports

Revision ID: 0009
Revises: 0008
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

_KIND_CHECK = "ck_task_journal_kind_valid"
_BACKUP = "_syncope_task_journal_events_backup_0009"
_EVENT_COLUMNS = "id, task_id, sequence, timestamp, event_type, payload"
_PLAN_COLUMNS = "plan_id, plan_task_id, artifact, artifact_sha256, apply_task_id"
_STEP_COLUMNS = "plan_id, action_index, state, code, observation"
_OLD_KINDS = "kind IN ('device_scan', 'catalog_scan', 'playlist_scan', 'matching', 'sync_plan', 'sync_apply')"
_NEW_KINDS = (
    "kind IN ('device_scan', 'catalog_scan', 'playlist_scan', 'matching', "
    "'sync_plan', 'sync_apply', 'playlist_discover', 'playlist_sync_plan', 'playlist_sync_apply')"
)

revision: str = "0009"
down_revision: str | None = "0008"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def _backup_table(table: str, backup: str) -> None:
    op.execute(sa.text(f"CREATE TABLE {backup} AS SELECT * FROM {table}"))


def _restore_table(table: str, backup: str, columns: str) -> None:
    op.execute(sa.text(f"DELETE FROM {table}"))
    op.execute(sa.text(f"INSERT INTO {table} ({columns}) SELECT {columns} FROM {backup}"))
    op.execute(sa.text(f"DROP TABLE {backup}"))


def _backup_existing_children() -> None:
    _backup_table("task_journal_events", _BACKUP)
    _backup_table("sync_steps", "_syncope_sync_steps_backup_0009")
    _backup_table("sync_plans", "_syncope_sync_plans_backup_0009")


def _restore_existing_children() -> None:
    _restore_table("sync_plans", "_syncope_sync_plans_backup_0009", _PLAN_COLUMNS)
    _restore_table("sync_steps", "_syncope_sync_steps_backup_0009", _STEP_COLUMNS)
    _restore_table("task_journal_events", _BACKUP, _EVENT_COLUMNS)


def _replace_kind_check(expression: str) -> None:
    with op.batch_alter_table("task_journal", schema=None) as batch_op:
        batch_op.drop_constraint(_KIND_CHECK, type_="check")
        batch_op.create_check_constraint(_KIND_CHECK, expression)


def upgrade() -> None:
    _backup_existing_children()
    _replace_kind_check(_NEW_KINDS)
    _restore_existing_children()
    violations = op.get_bind().execute(sa.text("PRAGMA foreign_key_check")).fetchall()
    if violations:
        raise RuntimeError(f"foreign key violations after playlist sync migration: {violations!r}")
    op.create_table(
        "playlist_sync_plans",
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
        sa.CheckConstraint("length(artifact_sha256) = 64", name="artifact_sha256_length"),
    )
    op.create_table(
        "playlist_sync_steps",
        sa.Column(
            "plan_id",
            sa.Text(),
            sa.ForeignKey("playlist_sync_plans.plan_id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("action_index", sa.Integer(), nullable=False),
        sa.Column("state", sa.Text(), nullable=False),
        sa.Column("code", sa.Text(), nullable=True),
        sa.Column("backup", sa.LargeBinary(), nullable=True),
        sa.Column("backup_sha256", sa.Text(), nullable=True),
        sa.Column("observation", sa.Text(), nullable=True),
        sa.PrimaryKeyConstraint("plan_id", "action_index"),
        sa.CheckConstraint("action_index >= 0", name="action_index_nonnegative"),
        sa.CheckConstraint(
            "state IN ('pending', 'running', 'done', 'failed', 'uncertain')",
            name="state_valid",
        ),
        sa.CheckConstraint(
            "observation IS NULL OR observation IN ('original', 'published', 'divergent', 'absent', 'unknown')",
            name="observation_valid",
        ),
        sa.CheckConstraint("(backup IS NULL) = (backup_sha256 IS NULL)", name="backup_pair_valid"),
    )
    op.create_table(
        "playlist_sync_audio_guards",
        sa.Column(
            "plan_id",
            sa.Text(),
            sa.ForeignKey("playlist_sync_plans.plan_id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("action_index", sa.Integer(), nullable=False),
        sa.Column("device_id", sa.Text(), nullable=False),
        sa.Column("path", sa.Text(), nullable=False),
        sa.Column("physical_key", sa.Text(), nullable=False),
        sa.Column("size", sa.Integer(), nullable=False),
        sa.Column("modified_at", sa.DateTime(), nullable=False),
        sa.Column("sha256", sa.Text(), nullable=True),
        sa.Column("track_id", sa.Text(), nullable=False),
        sa.PrimaryKeyConstraint("plan_id", "action_index"),
        sa.CheckConstraint("action_index >= 0", name="guard_action_index_nonnegative"),
        sa.CheckConstraint("size >= 0", name="guard_size_nonnegative"),
        sa.CheckConstraint("sha256 IS NULL OR length(sha256) = 64", name="guard_sha256_length"),
    )
    op.create_index(
        "uq_playlist_sync_guard_key",
        "playlist_sync_audio_guards",
        ["plan_id", "device_id", "physical_key"],
        unique=True,
    )
    op.create_table(
        "playlist_sync_duplicates",
        sa.Column(
            "plan_id",
            sa.Text(),
            sa.ForeignKey("playlist_sync_plans.plan_id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("device_id", sa.Text(), nullable=False),
        sa.Column("kept_position", sa.Integer(), nullable=False),
        sa.Column("duplicate_position", sa.Integer(), nullable=False),
        sa.Column("evidence", sa.Text(), nullable=False),
        sa.Column("removed", sa.Boolean(), nullable=False),
        sa.PrimaryKeyConstraint("plan_id", "device_id", "kept_position", "duplicate_position"),
        sa.CheckConstraint("kept_position >= 0", name="duplicate_kept_nonnegative"),
        sa.CheckConstraint("duplicate_position > kept_position", name="duplicate_after_kept"),
        sa.CheckConstraint("evidence IN ('same_path', 'full_sha256')", name="duplicate_evidence_valid"),
    )
    op.create_table(
        "playlist_sync_issues",
        sa.Column(
            "plan_id",
            sa.Text(),
            sa.ForeignKey("playlist_sync_plans.plan_id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("code", sa.Text(), nullable=False),
        sa.Column("device_id", sa.Text(), nullable=True),
        sa.Column("line", sa.Integer(), nullable=True),
        sa.Column("blocking", sa.Boolean(), nullable=False),
        sa.PrimaryKeyConstraint("plan_id", "code", "device_id", "line"),
        sa.CheckConstraint("line IS NULL OR line >= 1", name="issue_line_positive"),
    )
    op.execute(
        "CREATE UNIQUE INDEX uq_playlist_sync_issue_key ON playlist_sync_issues "
        "(plan_id, code, COALESCE(device_id, ''), COALESCE(line, 0))"
    )
    op.create_table(
        "playlist_scan_reports",
        sa.Column(
            "task_id",
            sa.Text(),
            sa.ForeignKey("task_journal.task_id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("proposal_json", sa.Text(), nullable=False),
        sa.Column("score_bps", sa.Integer(), nullable=False),
        sa.Column("matched_by", sa.Text(), nullable=False),
        sa.Column("status", sa.Text(), nullable=False),
        sa.PrimaryKeyConstraint("task_id", "proposal_json"),
        sa.CheckConstraint("score_bps >= 0 AND score_bps <= 10000", name="scan_score_range"),
        sa.CheckConstraint("matched_by IN ('name', 'content')", name="scan_matched_by_valid"),
        sa.CheckConstraint("status IN ('eligible', 'ambiguous', 'unverified')", name="scan_status_valid"),
    )


def downgrade() -> None:
    op.execute(
        sa.text(
            "DELETE FROM task_journal_events WHERE task_id IN "
            "(SELECT task_id FROM task_journal WHERE kind IN "
            "('playlist_discover', 'playlist_sync_plan', 'playlist_sync_apply'))"
        )
    )
    op.execute(
        sa.text(
            "DELETE FROM task_journal WHERE kind IN "
            "('playlist_discover', 'playlist_sync_plan', 'playlist_sync_apply')"
        )
    )
    op.drop_table("playlist_scan_reports")
    op.execute("DROP INDEX IF EXISTS uq_playlist_sync_issue_key")
    op.drop_table("playlist_sync_issues")
    op.drop_table("playlist_sync_duplicates")
    op.drop_index("uq_playlist_sync_guard_key", table_name="playlist_sync_audio_guards")
    op.drop_table("playlist_sync_audio_guards")
    op.drop_table("playlist_sync_steps")
    op.drop_table("playlist_sync_plans")
    _backup_existing_children()
    _replace_kind_check(_OLD_KINDS)
    _restore_existing_children()
    violations = op.get_bind().execute(sa.text("PRAGMA foreign_key_check")).fetchall()
    if violations:
        raise RuntimeError(f"foreign key violations after playlist sync downgrade: {violations!r}")
