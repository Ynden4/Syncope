"""ORM rows for the track catalog (ADR-0004, ADR-0020, ADR-0027)."""

from __future__ import annotations

from datetime import datetime

from sqlalchemy import Boolean, CheckConstraint, ForeignKey, Index, Integer, Text, UniqueConstraint, text
from sqlalchemy.orm import Mapped, mapped_column, relationship

from syncope.db.models.base import Base


class TrackRow(Base):
    """Persisted track version.

    `id` is a surrogate key for compact references; `track_id` is the stable
    domain identity. `meta_hash` is deliberately non-unique. Presence is split
    into `locations_scanned` plus zero or more `track_locations` rows so that
    "not scanned" and "confirmed absent" remain distinguishable.
    """

    __tablename__ = "tracks"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    track_id: Mapped[str] = mapped_column(Text, nullable=False)
    filename: Mapped[str] = mapped_column(Text, nullable=False)
    filename_fold: Mapped[str] = mapped_column(Text, nullable=False)
    duration: Mapped[int] = mapped_column(Integer, nullable=False)
    meta_hash: Mapped[str] = mapped_column(Text, nullable=False)
    is_deleted: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default=text("0"))
    locations_scanned: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default=text("0"))
    artist: Mapped[str | None] = mapped_column(Text, nullable=True)
    title: Mapped[str | None] = mapped_column(Text, nullable=True)
    album: Mapped[str | None] = mapped_column(Text, nullable=True)
    album_artist: Mapped[str | None] = mapped_column(Text, nullable=True)
    artist_fold: Mapped[str | None] = mapped_column(Text, nullable=True)
    title_fold: Mapped[str | None] = mapped_column(Text, nullable=True)
    album_fold: Mapped[str | None] = mapped_column(Text, nullable=True)
    year: Mapped[int | None] = mapped_column(Integer, nullable=True)
    track_number: Mapped[int | None] = mapped_column(Integer, nullable=True)
    disc_number: Mapped[int | None] = mapped_column(Integer, nullable=True)
    bitrate: Mapped[int | None] = mapped_column(Integer, nullable=True)
    format: Mapped[str | None] = mapped_column(Text, nullable=True)
    raw_tags: Mapped[str | None] = mapped_column(Text, nullable=True)

    locations: Mapped[list[TrackLocationRow]] = relationship(
        back_populates="track",
        cascade="all, delete-orphan",
        lazy="raise",
        order_by="TrackLocationRow.device_id",
    )

    __table_args__ = (
        UniqueConstraint("track_id"),
        CheckConstraint("duration > 0", name="duration_positive"),
        Index("ix_tracks_track_id", "track_id"),
        Index("ix_tracks_filename_fold", "filename_fold"),
        Index("ix_tracks_meta_hash", "meta_hash"),
        Index("ix_tracks_is_deleted", "is_deleted"),
        Index("ix_tracks_artist_fold", "artist_fold"),
        Index("ix_tracks_title_fold", "title_fold"),
        Index("ix_tracks_album_fold", "album_fold"),
        Index("ix_tracks_format", "format"),
    )


class TrackLocationRow(Base):
    """One physical presence of a track on a device.

    Physical `(device_id, path_key)` is unique across all tracks, including
    soft-deleted ones: the catalog reconciles a repeated scan by path and never
    creates a second owner of the same file (ADR-0027). Fact columns are
    nullable so legacy rows stay explicitly unknown instead of synthesized.
    """

    __tablename__ = "track_locations"

    track_id: Mapped[str] = mapped_column(
        Text,
        ForeignKey("tracks.track_id", ondelete="CASCADE"),
        primary_key=True,
    )
    device_id: Mapped[str] = mapped_column(Text, primary_key=True)
    path_key: Mapped[str] = mapped_column(Text, primary_key=True)
    raw_path: Mapped[str] = mapped_column(Text, nullable=False)
    platform: Mapped[str] = mapped_column(Text, nullable=False)
    path_key_raw: Mapped[str] = mapped_column(Text, nullable=False)
    path_key_folded: Mapped[str] = mapped_column(Text, nullable=False)
    size: Mapped[int | None] = mapped_column(Integer, nullable=True)
    modified_at: Mapped[datetime | None] = mapped_column(nullable=True)
    last_observed_at: Mapped[datetime | None] = mapped_column(nullable=True)
    source_task_id: Mapped[str | None] = mapped_column(Text, nullable=True)
    fast_hash_algorithm: Mapped[str | None] = mapped_column(Text, nullable=True)
    fast_hash_version: Mapped[int | None] = mapped_column(Integer, nullable=True)
    fast_hash_digest: Mapped[str | None] = mapped_column(Text, nullable=True)
    fast_hash_bytes: Mapped[int | None] = mapped_column(Integer, nullable=True)
    fast_hash_prefix_bytes: Mapped[int | None] = mapped_column(Integer, nullable=True)
    full_hash_algorithm: Mapped[str | None] = mapped_column(Text, nullable=True)
    full_hash_version: Mapped[int | None] = mapped_column(Integer, nullable=True)
    full_hash_digest: Mapped[str | None] = mapped_column(Text, nullable=True)
    full_hash_bytes: Mapped[int | None] = mapped_column(Integer, nullable=True)
    full_hash_prefix_bytes: Mapped[int | None] = mapped_column(Integer, nullable=True)

    track: Mapped[TrackRow] = relationship(back_populates="locations", lazy="raise")

    __table_args__ = (
        CheckConstraint("platform IN ('windows', 'posix')", name="platform_valid"),
        UniqueConstraint("device_id", "path_key", name="uq_track_locations_device_path"),
        Index("ix_track_locations_device_path", "device_id", "path_key"),
    )
