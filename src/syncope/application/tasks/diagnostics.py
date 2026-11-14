"""Scan summaries and typed error diagnostics (ADR-0026).

Diagnostics are bounded: the first 100 issues with escaped, length-limited
messages plus the number of dropped entries. Tracebacks and secrets are never
stored as user payloads.
"""

from __future__ import annotations

from syncope.application.dto.tasks import (
    MAX_DIAGNOSTICS,
    MAX_ERROR_MESSAGE_LENGTH,
    MAX_MESSAGE_LENGTH,
    TaskDiagnostic,
    TaskError,
    TaskProgress,
    TaskSummary,
    bounded_text,
)
from syncope.domain.devices.scan import ScanResult


def build_summary(result: ScanResult, progress: TaskProgress, duration_seconds: float) -> TaskSummary:
    """Summarize a returned scan; the full entry list never enters the journal."""
    kept = result.issues[:MAX_DIAGNOSTICS]
    return TaskSummary(
        directories=progress.directories,
        files=len(result.entries),
        issues=len(result.issues),
        complete=result.complete,
        duration_seconds=max(duration_seconds, 0.0),
        diagnostics=tuple(
            TaskDiagnostic(
                path=bounded_text(issue.path, MAX_ERROR_MESSAGE_LENGTH),
                kind=issue.kind.value,
                message=bounded_text(issue.message, MAX_MESSAGE_LENGTH),
            )
            for issue in kept
        ),
        dropped_diagnostics=len(result.issues) - len(kept),
    )


def transport_error(exc: Exception) -> TaskError:
    """Failure to obtain a transport (connection, capability, configuration)."""
    return TaskError(
        code="transport_unavailable",
        message=bounded_text(f"{type(exc).__name__}: {exc}", MAX_ERROR_MESSAGE_LENGTH),
    )


def scan_error(exc: Exception) -> TaskError:
    """Failure raised by the transport while scanning."""
    return TaskError(
        code="scan_failed",
        message=bounded_text(f"{type(exc).__name__}: {exc}", MAX_ERROR_MESSAGE_LENGTH),
    )


def journal_error(exc: Exception) -> TaskError:
    """A durable write failed; the scan is stopped instead of reporting success."""
    return TaskError(
        code="journal_write_failed",
        message=bounded_text(f"{type(exc).__name__}: {exc}", MAX_ERROR_MESSAGE_LENGTH),
    )


def executor_lost_error() -> TaskError:
    """Reason recorded when recovery interrupts an unfinished task."""
    return TaskError(
        code="executor_lost",
        message="the previous executor stopped without finishing this task; it was not retried",
    )
