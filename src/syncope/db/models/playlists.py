"""ORM rows for playlists and their ordered entries (ADR-0004, ADR-0020)."""

from __future__ import annotations

from sqlalchemy import CheckConstraint, ForeignKey, Index, Integer, Text, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column, relationship

from syncope.db.models.base import Base
from syncope.db.models.tracks import TrackRow


class PlaylistRow(Base):
    """Persisted playlist copy stored at one physical device location."""

    __tablename__ = "playlists"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    playlist_id: Mapped[str] = mapped_column(Text, nullable=False)
    name: Mapped[str] = mapped_column(Text, nullable=False)
    name_fold: Mapped[str] = mapped_column(Text, nullable=False)
    filename: Mapped[str] = mapped_column(Text, nullable=False)
    relative_path: Mapped[str] = mapped_column(Text, nullable=False)
    device_id: Mapped[str] = mapped_column(Text, nullable=False)
    raw_path: Mapped[str] = mapped_column(Text, nullable=False)
    location_key: Mapped[str] = mapped_column(Text, nullable=False)
    format: Mapped[str] = mapped_column(Text, nullable=False)

    entries: Mapped[list[PlaylistEntryRow]] = relationship(
        back_populates="playlist",
        cascade="all, delete-orphan",
        lazy="raise",
        order_by="PlaylistEntryRow.position",
    )

    __table_args__ = (
        UniqueConstraint("playlist_id"),
        UniqueConstraint("device_id", "location_key"),
        Index("ix_playlists_playlist_id", "playlist_id"),
        Index("ix_playlists_name_fold", "name_fold"),
        Index("ix_playlists_format", "format"),
    )


class PlaylistEntryRow(Base):
    """One ordered entry of a playlist; repetitions are preserved by position."""

    __tablename__ = "playlist_entries"

    playlist_id: Mapped[int] = mapped_column(
        Integer,
        ForeignKey("playlists.id", ondelete="CASCADE"),
        primary_key=True,
    )
    position: Mapped[int] = mapped_column(Integer, primary_key=True)
    track_id: Mapped[str] = mapped_column(
        Text,
        ForeignKey("tracks.track_id", ondelete="RESTRICT"),
        nullable=False,
    )

    playlist: Mapped[PlaylistRow] = relationship(back_populates="entries", lazy="raise")
    track: Mapped[TrackRow] = relationship(lazy="raise")

    __table_args__ = (
        CheckConstraint("position >= 0", name="position_non_negative"),
        Index("ix_playlist_entries_track_id", "track_id"),
    )
