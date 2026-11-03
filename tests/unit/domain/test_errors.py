"""Unit tests for the domain error hierarchy (`syncope.exceptions` plus `domain/*/errors.py`)."""

import pytest

from syncope.domain.deletion.errors import InvalidDeletionStepError, UnscannedTrackError
from syncope.domain.devices.errors import (
    EmptyDeviceIdError,
    EmptyDeviceRootError,
    InvalidDeviceRootsError,
    InvalidFilePreconditionError,
    InvalidScanProgressError,
    InvalidScanResultError,
)
from syncope.domain.matching.errors import InvalidMatchEvidenceError
from syncope.domain.paths.errors import InvalidPathError
from syncope.domain.playlists.errors import InvalidPlaylistFilterError, InvalidPlaylistIdError
from syncope.domain.snapshots.errors import (
    InvalidDeviceSnapshotError,
    SnapshotCoverageError,
    SnapshotDeviceMismatchError,
)
from syncope.domain.sync.errors import InvalidSyncActionError
from syncope.domain.tracks.errors import (
    InvalidTrackDurationError,
    InvalidTrackFilterError,
    InvalidTrackIdError,
    TrackNotInListError,
)
from syncope.exceptions import DomainError, SyncopeBaseError

DOMAIN_ERRORS = [
    InvalidDeletionStepError,
    UnscannedTrackError,
    EmptyDeviceIdError,
    EmptyDeviceRootError,
    InvalidDeviceRootsError,
    InvalidFilePreconditionError,
    InvalidMatchEvidenceError,
    InvalidScanProgressError,
    InvalidScanResultError,
    InvalidPathError,
    InvalidPlaylistFilterError,
    InvalidPlaylistIdError,
    InvalidDeviceSnapshotError,
    SnapshotCoverageError,
    SnapshotDeviceMismatchError,
    InvalidSyncActionError,
    InvalidTrackDurationError,
    InvalidTrackFilterError,
    InvalidTrackIdError,
    TrackNotInListError,
]


class TestDomainErrorHierarchy:
    """Every domain error is a direct `DomainError`, and that one is a Syncope error."""

    def test_domain_error_is_a_syncope_error(self) -> None:
        assert issubclass(DomainError, SyncopeBaseError)
        assert issubclass(DomainError, Exception)

    @pytest.mark.parametrize("error", DOMAIN_ERRORS)
    def test_error_belongs_to_the_domain_layer(self, error: type[DomainError]) -> None:
        assert issubclass(error, DomainError)
        assert issubclass(error, SyncopeBaseError)

    @pytest.mark.parametrize("error", DOMAIN_ERRORS)
    def test_error_is_a_direct_child_of_domain_error(self, error: type[DomainError]) -> None:
        assert error.__mro__[1] is DomainError

    def test_error_keeps_its_message(self) -> None:
        error = InvalidTrackDurationError("track duration must be positive, got 0")

        assert str(error) == "track duration must be positive, got 0"

    def test_specific_error_can_be_caught_as_domain_error(self) -> None:
        with pytest.raises(DomainError):
            raise UnscannedTrackError("cannot plan deletion")
