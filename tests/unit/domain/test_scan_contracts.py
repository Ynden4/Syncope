"""Unit tests for scan observation contracts (ADR-0020, ADR-0022)."""

from datetime import UTC, datetime

import pytest

from factories.paths import make_location
from factories.snapshots import make_snapshot
from syncope.domain.devices.errors import (
    InvalidFilePreconditionError,
    InvalidScanProgressError,
    InvalidScanResultError,
)
from syncope.domain.devices.scan import (
    FilePrecondition,
    ScanIssue,
    ScanIssueKind,
    ScanPhase,
    ScanProgress,
    ScanResult,
)
from syncope.domain.snapshots.errors import InvalidDeviceSnapshotError
from syncope.domain.snapshots.models import SnapshotResult


class TestScanIssue:
    """A scan issue names the path and a stable category."""

    def test_issue_is_kept(self) -> None:
        issue = ScanIssue(path=r"C:\Music\a.mp3", kind=ScanIssueKind.ACCESS_DENIED, message="denied")

        assert issue.path == r"C:\Music\a.mp3"
        assert issue.kind is ScanIssueKind.ACCESS_DENIED

    @pytest.mark.parametrize("path", ["", "bad\x00path"])
    def test_empty_or_control_path_is_rejected(self, path: str) -> None:
        with pytest.raises(InvalidScanResultError):
            ScanIssue(path=path, kind=ScanIssueKind.IO_ERROR, message="error")

    def test_empty_message_is_rejected(self) -> None:
        with pytest.raises(InvalidScanResultError):
            ScanIssue(path=r"C:\Music", kind=ScanIssueKind.IO_ERROR, message="  ")


class TestScanResult:
    """Issues make a scan incomplete and are kept as immutable tuples."""

    def test_empty_result_is_complete(self) -> None:
        result = ScanResult(entries=())

        assert result.complete is True
        assert result.entries == ()
        assert result.issues == ()

    def test_result_with_issue_is_incomplete(self) -> None:
        issue = ScanIssue(path=r"C:\Music", kind=ScanIssueKind.IO_ERROR, message="error")
        result = ScanResult(entries=(make_location(),), issues=[issue])  # type: ignore[arg-type]

        assert result.complete is False
        assert result.issues == (issue,)
        assert isinstance(result.issues, tuple)


class TestScanPhase:
    """Only terminal phases end a scan."""

    @pytest.mark.parametrize(
        ("phase", "terminal"),
        [
            (ScanPhase.STARTED, False),
            (ScanPhase.RUNNING, False),
            (ScanPhase.COMPLETED, True),
            (ScanPhase.FAILED, True),
            (ScanPhase.CANCELLED, True),
        ],
    )
    def test_terminal_phases(self, phase: ScanPhase, terminal: bool) -> None:
        assert phase.terminal is terminal


class TestScanProgress:
    """Progress carries monotonic counters and completeness only at the end."""

    def test_running_progress(self) -> None:
        progress = ScanProgress(
            phase=ScanPhase.RUNNING,
            directories=2,
            files=3,
            issues=1,
            root=r"C:\Music",
            path=r"C:\Music\Artist",
        )

        assert progress.complete is None
        assert (progress.directories, progress.files, progress.issues) == (2, 3, 1)

    def test_terminal_progress_requires_completeness(self) -> None:
        with pytest.raises(InvalidScanProgressError):
            ScanProgress(phase=ScanPhase.COMPLETED)

    def test_running_progress_rejects_completeness(self) -> None:
        with pytest.raises(InvalidScanProgressError):
            ScanProgress(phase=ScanPhase.RUNNING, complete=True)

    def test_negative_counters_are_rejected(self) -> None:
        with pytest.raises(InvalidScanProgressError):
            ScanProgress(phase=ScanPhase.RUNNING, directories=-1)

    def test_control_characters_are_rejected(self) -> None:
        with pytest.raises(InvalidScanProgressError):
            ScanProgress(phase=ScanPhase.RUNNING, path="bad\x00path")


class TestFilePrecondition:
    """An operation precondition is an observed size and aware timestamp."""

    def test_valid_precondition(self) -> None:
        value = FilePrecondition(size=10, modified_at=datetime(2026, 1, 1, tzinfo=UTC))

        assert value.size == 10

    @pytest.mark.parametrize("size", [-1, True])
    def test_invalid_size_is_rejected(self, size: int) -> None:
        with pytest.raises(InvalidFilePreconditionError):
            FilePrecondition(size=size, modified_at=datetime(2026, 1, 1, tzinfo=UTC))

    def test_naive_timestamp_is_rejected(self) -> None:
        with pytest.raises(InvalidFilePreconditionError):
            FilePrecondition(size=1, modified_at=datetime(2026, 1, 1))

    def test_from_timestamp_ns_matches_stat_precision(self) -> None:
        value = FilePrecondition.from_timestamp_ns(5, 1_700_000_000_123_456_700)

        assert value.size == 5
        assert value.modified_at.tzinfo is UTC
        assert value.modified_at.microsecond == 123_456

    def test_from_timestamp_ns_rejects_negative(self) -> None:
        with pytest.raises(InvalidFilePreconditionError):
            FilePrecondition.from_timestamp_ns(1, -1)


class TestSnapshotResult:
    """Snapshot completeness and reported issues cannot disagree."""

    def test_complete_snapshot_without_issues(self) -> None:
        result = SnapshotResult(snapshot=make_snapshot())

        assert result.snapshot.complete is True
        assert result.issues == ()

    def test_incomplete_snapshot_without_issues_is_rejected(self) -> None:
        snapshot = make_snapshot()
        incomplete = type(snapshot)(
            device_id=snapshot.device_id,
            taken_at=snapshot.taken_at,
            entries=snapshot.entries,
            kind=snapshot.kind,
            scope=snapshot.scope,
            scope_kind=snapshot.scope_kind,
            excluded=snapshot.excluded,
            complete=False,
        )

        with pytest.raises(InvalidDeviceSnapshotError):
            SnapshotResult(snapshot=incomplete)

    def test_complete_snapshot_with_issue_is_rejected(self) -> None:
        issue = ScanIssue(path=r"C:\Music", kind=ScanIssueKind.IO_ERROR, message="error")

        with pytest.raises(InvalidDeviceSnapshotError):
            SnapshotResult(snapshot=make_snapshot(), issues=(issue,))
