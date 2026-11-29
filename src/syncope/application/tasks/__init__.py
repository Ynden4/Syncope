"""Task journal, scan execution, cancellation and recovery (ADR-0026)."""

from syncope.application.tasks.diagnostics import build_catalog_summary, build_summary
from syncope.application.tasks.execution import ProgressPresenter, TaskOutcome
from syncope.application.tasks.manager import TaskManager
from syncope.application.tasks.ports import (
    Clock,
    TaskIdFactory,
    TaskJournalProtocol,
    TaskUnitOfWorkFactory,
    TaskUnitOfWorkProtocol,
)
from syncope.application.tasks.recovery import recover_unfinished

__all__ = [
    "Clock",
    "ProgressPresenter",
    "TaskIdFactory",
    "TaskJournalProtocol",
    "TaskManager",
    "TaskOutcome",
    "TaskUnitOfWorkFactory",
    "TaskUnitOfWorkProtocol",
    "build_catalog_summary",
    "build_summary",
    "recover_unfinished",
]
