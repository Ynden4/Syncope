"""Mapping of CLI failures to documented exit codes."""

from __future__ import annotations

from syncope.application.deletion.errors import (
    DeletionAmbiguousMatchError,
    DeletionConfirmationRequiredError,
    DeletionCoverageUnprovenError,
    DeletionInvalidConfigError,
    DeletionInvalidTargetError,
    DeletionPlanNotFoundError,
    DeletionPlanNotResumableError,
    DeletionPlanStartedError,
    DeletionStalePlanError,
)
from syncope.application.errors import (
    DeviceBusyError,
    ExecutorBusyError,
    InvalidRequestError,
    InvalidTaskDataError,
    SyncPlanConsumedError,
    TaskJournalError,
)
from syncope.application.full_sync.errors import (
    FullSyncApplyError,
    FullSyncPlanInvalidError,
    FullSyncPlanningError,
    FullSyncPlanStaleError,
)
from syncope.application.playlists.sync.discovery import DiscoveryLimitError
from syncope.application.playlists.sync.models import (
    PlaylistSyncPlanConsumedError,
    PlaylistSyncPlanNotFoundError,
)
from syncope.config.errors import ConfigError
from syncope.db.errors import DatabaseError
from syncope.exceptions import SyncopeBaseError
from syncope.logging.errors import LoggingError
from syncope.ui.cli import render


def _exit_code(exc: BaseException) -> int:
    if isinstance(exc, (ExecutorBusyError, DeviceBusyError)):
        return render.EXIT_BUSY
    if isinstance(exc, (SyncPlanConsumedError, PlaylistSyncPlanConsumedError, PlaylistSyncPlanNotFoundError)):
        return render.EXIT_INVALID
    if isinstance(exc, DiscoveryLimitError):
        return render.EXIT_PARTIAL
    if isinstance(exc, FullSyncApplyError):
        return render.EXIT_PARTIAL if exc.partial else render.EXIT_FAILURE
    if isinstance(exc, (FullSyncPlanStaleError, FullSyncPlanInvalidError)):
        return render.EXIT_PARTIAL
    if isinstance(exc, FullSyncPlanningError):
        if exc.code in ("playlist_pair_invalid", "sync_delete_confirmation_required"):
            return render.EXIT_INVALID
        return render.EXIT_PARTIAL
    if isinstance(
        exc,
        (
            DeletionPlanNotFoundError,
            DeletionConfirmationRequiredError,
            DeletionPlanStartedError,
            DeletionPlanNotResumableError,
            DeletionInvalidTargetError,
            DeletionInvalidConfigError,
        ),
    ):
        return render.EXIT_INVALID
    if isinstance(
        exc,
        (
            DeletionAmbiguousMatchError,
            DeletionCoverageUnprovenError,
            DeletionStalePlanError,
        ),
    ):
        return render.EXIT_PARTIAL
    if isinstance(exc, (ConfigError, InvalidRequestError, InvalidTaskDataError, ValueError)):
        return render.EXIT_INVALID
    if isinstance(exc, (TaskJournalError, DatabaseError, LoggingError, SyncopeBaseError)):
        return render.EXIT_FAILURE
    return render.EXIT_FAILURE


__all__ = ["_exit_code"]
