"""music catalog observations and catalog task kind

Revision ID: 0003
Revises: 0002
Create Date: 2026-11-18

Adds nullable location observation facts, the physical `(device_id, path_key)`
uniqueness required for idempotent catalog ingestion and the `catalog_scan`
task kind (ADR-0027). Legacy location facts stay NULL; nothing is synthesized.

Downgrade removes only the new columns/constraints and deletes catalog journal
rows, because the previous payload reader cannot understand them. Existing
`device_scan` v1 history and track/playlist references are preserved.
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0003"
down_revision: str | None = "0002"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_FACT_COLUMNS = (
    sa.Column("size", sa.Integer(), nullable=True),
    sa.Column("modified_at", sa.DateTime(), nullable=True),
    sa.Column("last_observed_at", sa.DateTime(), nullable=True),
    sa.Column("source_task_id", sa.Text(), nullable=True),
    sa.Column("fast_hash_algorithm", sa.Text(), nullable=True),
    sa.Column("fast_hash_version", sa.Integer(), nullable=True),
    sa.Column("fast_hash_digest", sa.Text(), nullable=True),
    sa.Column("fast_hash_bytes", sa.Integer(), nullable=True),
    sa.Column("fast_hash_prefix_bytes", sa.Integer(), nullable=True),
    sa.Column("full_hash_algorithm", sa.Text(), nullable=True),
    sa.Column("full_hash_version", sa.Integer(), nullable=True),
    sa.Column("full_hash_digest", sa.Text(), nullable=True),
    sa.Column("full_hash_bytes", sa.Integer(), nullable=True),
    sa.Column("full_hash_prefix_bytes", sa.Integer(), nullable=True),
)


def _refuse_duplicate_locations() -> None:
    """Stop with explicit conflicting keys instead of choosing a path owner."""
    connection = op.get_bind()
    duplicates = connection.execute(
        sa.text(
            "SELECT device_id, path_key, COUNT(*) AS amount "
            "FROM track_locations GROUP BY device_id, path_key "
            "HAVING COUNT(*) > 1 ORDER BY device_id, path_key LIMIT 20"
        )
    ).fetchall()
    if duplicates:
        rendered = ", ".join(f"{row[0]}:{row[1]} ({row[2]})" for row in duplicates)
        raise RuntimeError(
            "catalog migration refused: physical locations have multiple owners; "
            f"resolve them explicitly before upgrading: {rendered}"
        )


def upgrade() -> None:
    _refuse_duplicate_locations()
    with op.batch_alter_table("track_locations", schema=None) as batch_op:
        for column in _FACT_COLUMNS:
            batch_op.add_column(column)
        batch_op.create_unique_constraint(
            "uq_track_locations_device_path",
            ["device_id", "path_key"],
        )
    with op.batch_alter_table("task_journal", schema=None) as batch_op:
        batch_op.create_check_constraint(
            "ck_task_journal_kind_valid",
            "kind IN ('device_scan', 'catalog_scan')",
        )


def downgrade() -> None:
    connection = op.get_bind()
    connection.execute(
        sa.text(
            "DELETE FROM task_journal_events WHERE task_id IN "
            "(SELECT task_id FROM task_journal WHERE kind = 'catalog_scan')"
        )
    )
    connection.execute(sa.text("DELETE FROM task_journal WHERE kind = 'catalog_scan'"))
    with op.batch_alter_table("task_journal", schema=None) as batch_op:
        batch_op.drop_constraint("ck_task_journal_kind_valid", type_="check")
    with op.batch_alter_table("track_locations", schema=None) as batch_op:
        batch_op.drop_constraint("uq_track_locations_device_path", type_="unique")
        for column in reversed(_FACT_COLUMNS):
            batch_op.drop_column(column.name)
