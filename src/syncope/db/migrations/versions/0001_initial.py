"""initial catalog schema

Revision ID: 0001
Revises:
Create Date: 2026-11-04

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0001"
down_revision: str | None = None
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "tracks",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("track_id", sa.Text(), nullable=False),
        sa.Column("filename", sa.Text(), nullable=False),
        sa.Column("filename_fold", sa.Text(), nullable=False),
        sa.Column("duration", sa.Integer(), nullable=False),
        sa.Column("meta_hash", sa.Text(), nullable=False),
        sa.Column("is_deleted", sa.Boolean(), server_default=sa.text("0"), nullable=False),
        sa.Column("locations_scanned", sa.Boolean(), server_default=sa.text("0"), nullable=False),
        sa.Column("artist", sa.Text(), nullable=True),
        sa.Column("title", sa.Text(), nullable=True),
        sa.Column("album", sa.Text(), nullable=True),
        sa.Column("album_artist", sa.Text(), nullable=True),
        sa.Column("artist_fold", sa.Text(), nullable=True),
        sa.Column("title_fold", sa.Text(), nullable=True),
        sa.Column("album_fold", sa.Text(), nullable=True),
        sa.Column("year", sa.Integer(), nullable=True),
        sa.Column("track_number", sa.Integer(), nullable=True),
        sa.Column("disc_number", sa.Integer(), nullable=True),
        sa.Column("bitrate", sa.Integer(), nullable=True),
        sa.Column("format", sa.Text(), nullable=True),
        sa.CheckConstraint("duration > 0", name=op.f("ck_tracks_duration_positive")),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_tracks")),
        sa.UniqueConstraint("track_id", name=op.f("uq_tracks_track_id")),
    )
    with op.batch_alter_table("tracks", schema=None) as batch_op:
        batch_op.create_index("ix_tracks_album_fold", ["album_fold"], unique=False)
        batch_op.create_index("ix_tracks_artist_fold", ["artist_fold"], unique=False)
        batch_op.create_index("ix_tracks_filename_fold", ["filename_fold"], unique=False)
        batch_op.create_index("ix_tracks_format", ["format"], unique=False)
        batch_op.create_index("ix_tracks_is_deleted", ["is_deleted"], unique=False)
        batch_op.create_index("ix_tracks_meta_hash", ["meta_hash"], unique=False)
        batch_op.create_index("ix_tracks_title_fold", ["title_fold"], unique=False)
        batch_op.create_index("ix_tracks_track_id", ["track_id"], unique=False)

    op.create_table(
        "track_locations",
        sa.Column("track_id", sa.Text(), nullable=False),
        sa.Column("device_id", sa.Text(), nullable=False),
        sa.Column("path_key", sa.Text(), nullable=False),
        sa.Column("raw_path", sa.Text(), nullable=False),
        sa.Column("platform", sa.Text(), nullable=False),
        sa.Column("path_key_raw", sa.Text(), nullable=False),
        sa.Column("path_key_folded", sa.Text(), nullable=False),
        sa.CheckConstraint("platform IN ('windows', 'posix')", name=op.f("ck_track_locations_platform_valid")),
        sa.ForeignKeyConstraint(
            ["track_id"],
            ["tracks.track_id"],
            name=op.f("fk_track_locations_track_id_tracks"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("track_id", "device_id", "path_key", name=op.f("pk_track_locations")),
    )
    with op.batch_alter_table("track_locations", schema=None) as batch_op:
        batch_op.create_index("ix_track_locations_device_path", ["device_id", "path_key"], unique=False)

    op.create_table(
        "playlists",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("playlist_id", sa.Text(), nullable=False),
        sa.Column("name", sa.Text(), nullable=False),
        sa.Column("name_fold", sa.Text(), nullable=False),
        sa.Column("filename", sa.Text(), nullable=False),
        sa.Column("relative_path", sa.Text(), nullable=False),
        sa.Column("device_id", sa.Text(), nullable=False),
        sa.Column("raw_path", sa.Text(), nullable=False),
        sa.Column("location_key", sa.Text(), nullable=False),
        sa.Column("format", sa.Text(), nullable=False),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_playlists")),
        sa.UniqueConstraint("device_id", "location_key", name=op.f("uq_playlists_device_id")),
        sa.UniqueConstraint("playlist_id", name=op.f("uq_playlists_playlist_id")),
    )
    with op.batch_alter_table("playlists", schema=None) as batch_op:
        batch_op.create_index("ix_playlists_format", ["format"], unique=False)
        batch_op.create_index("ix_playlists_name_fold", ["name_fold"], unique=False)
        batch_op.create_index("ix_playlists_playlist_id", ["playlist_id"], unique=False)

    op.create_table(
        "playlist_entries",
        sa.Column("playlist_id", sa.Integer(), nullable=False),
        sa.Column("position", sa.Integer(), nullable=False),
        sa.Column("track_id", sa.Text(), nullable=False),
        sa.CheckConstraint("position >= 0", name=op.f("ck_playlist_entries_position_non_negative")),
        sa.ForeignKeyConstraint(
            ["playlist_id"],
            ["playlists.id"],
            name=op.f("fk_playlist_entries_playlist_id_playlists"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["track_id"],
            ["tracks.track_id"],
            name=op.f("fk_playlist_entries_track_id_tracks"),
            ondelete="RESTRICT",
        ),
        sa.PrimaryKeyConstraint("playlist_id", "position", name=op.f("pk_playlist_entries")),
    )
    with op.batch_alter_table("playlist_entries", schema=None) as batch_op:
        batch_op.create_index("ix_playlist_entries_track_id", ["track_id"], unique=False)


def downgrade() -> None:
    with op.batch_alter_table("playlist_entries", schema=None) as batch_op:
        batch_op.drop_index("ix_playlist_entries_track_id")

    op.drop_table("playlist_entries")

    with op.batch_alter_table("playlists", schema=None) as batch_op:
        batch_op.drop_index("ix_playlists_playlist_id")
        batch_op.drop_index("ix_playlists_name_fold")
        batch_op.drop_index("ix_playlists_format")

    op.drop_table("playlists")

    with op.batch_alter_table("track_locations", schema=None) as batch_op:
        batch_op.drop_index("ix_track_locations_device_path")

    op.drop_table("track_locations")

    with op.batch_alter_table("tracks", schema=None) as batch_op:
        batch_op.drop_index("ix_tracks_track_id")
        batch_op.drop_index("ix_tracks_title_fold")
        batch_op.drop_index("ix_tracks_meta_hash")
        batch_op.drop_index("ix_tracks_is_deleted")
        batch_op.drop_index("ix_tracks_format")
        batch_op.drop_index("ix_tracks_filename_fold")
        batch_op.drop_index("ix_tracks_artist_fold")
        batch_op.drop_index("ix_tracks_album_fold")

    op.drop_table("tracks")
