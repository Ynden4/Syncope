"""Errors of the playlist sync slice."""

from __future__ import annotations

from syncope.application.errors import InvalidRequestError
from syncope.exceptions import ApplicationError


class PlaylistSyncError(ApplicationError):
    """Root error of the playlist sync slice."""


class InvalidPlaylistSyncPlanError(PlaylistSyncError):
    """A plan or one of its parts violates the sealed contract."""


class PlaylistSyncPlanNotFoundError(PlaylistSyncError):
    """No usable sealed playlist sync plan exists for the requested id."""


class PlaylistSyncPlanConsumedError(PlaylistSyncError):
    """The sealed playlist sync plan is already claimed by an apply task."""


class PlaylistPlanStaleError(PlaylistSyncError):
    """The live configuration or bytes no longer match the stored plan."""


class PlaylistPlanInvalidError(PlaylistSyncError):
    """A stored plan artifact is corrupt, tampered or unusable."""


class PlaylistPlanLimitError(PlaylistSyncError):
    """A whole-plan input or output cap would be exceeded."""


class DiscoveryError(ApplicationError):
    """Root error of playlist pair discovery."""


class DiscoveryLimitError(DiscoveryError):
    """A discovery cap would be exceeded; no truncated result may be saved."""


class InvalidDiscoveryInputError(DiscoveryError):
    """A candidate header or reservation is structurally invalid."""


class DiscoveryReportInvalidError(DiscoveryError):
    """A stored or encoded discovery report is malformed or noncanonical."""


class PlaylistSyncReadError(PlaylistSyncError):
    """A playlist copy could not be read or resolved as one exact source."""


class PlaylistCopyMissingError(PlaylistSyncReadError):
    """The selected playlist file does not exist as a regular managed file."""


class PlaylistCopyChangedError(PlaylistSyncReadError):
    """The playlist changed between observation and verified reading."""


class PlaylistCopyUnresolvedError(PlaylistSyncReadError):
    """One playlist line has no single nondeleted catalog owner or live file."""

    def __init__(self, message: str, *, line: int | None = None) -> None:
        super().__init__(message)
        self.line = line


class PlaylistCopyClaimedError(PlaylistSyncReadError):
    """The playlist path contains an unfinished exclusive-create claim."""

    def __init__(self, message: str, *, token: str) -> None:
        super().__init__(message)
        self.token = token


class PlaylistTranslationError(PlaylistSyncError):
    """A cross-device route is missing, contradictory or not content-verified."""

    def __init__(self, message: str, *, code: str) -> None:
        super().__init__(message)
        if code not in ("track_missing", "track_ambiguous"):
            raise ValueError("translation error code must be track_missing or track_ambiguous")
        self.code = code


class MergeTranslationError(InvalidPlaylistSyncPlanError):
    """An appended occurrence has no resolved local translation."""


class PlaylistDiscoveryError(InvalidRequestError):
    """Discovery request or save snapshot is invalid."""


__all__ = [
    "DiscoveryError",
    "DiscoveryLimitError",
    "DiscoveryReportInvalidError",
    "InvalidDiscoveryInputError",
    "InvalidPlaylistSyncPlanError",
    "MergeTranslationError",
    "PlaylistCopyChangedError",
    "PlaylistCopyMissingError",
    "PlaylistCopyUnresolvedError",
    "PlaylistDiscoveryError",
    "PlaylistPlanInvalidError",
    "PlaylistPlanLimitError",
    "PlaylistPlanStaleError",
    "PlaylistSyncError",
    "PlaylistSyncPlanConsumedError",
    "PlaylistSyncPlanNotFoundError",
    "PlaylistSyncReadError",
    "PlaylistTranslationError",
]
