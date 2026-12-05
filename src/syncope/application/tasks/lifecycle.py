"""Task transitions, terminal finalization and restart recovery."""

from __future__ import annotations

import asyncio
import contextlib
import logging
from collections.abc import Awaitable, Callable, Coroutine
from typing import Any

from syncope.application.dto.tasks import TaskError, TaskEventDraft, TaskEventType, TaskId, TaskRecord
from syncope.application.errors import TaskJournalError
from syncope.application.tasks.execution import TaskExecution, TaskOutcome, TaskResult
from syncope.application.tasks.handlers import ResultHandlers
from syncope.application.tasks.ports import (
    Clock,
    TaskJournalProtocol,
    TaskUnitOfWorkFactory,
    TaskUnitOfWorkProtocol,
)
from syncope.application.tasks.recovery import recover_unfinished

logger = logging.getLogger(__name__)


class TaskLifecycle:
    """Own the durable transitions, terminal outcome and cleanup deadline."""

    def __init__(
        self,
        uow_factory: TaskUnitOfWorkFactory,
        *,
        clock: Clock,
        cleanup_timeout: float,
        release: Callable[[TaskId], None],
        handlers: ResultHandlers | None = None,
    ) -> None:
        self._uow_factory = uow_factory
        self._clock = clock
        self._cleanup_timeout = cleanup_timeout
        self._release = release
        self._handlers = handlers or ResultHandlers()

    async def recover(self) -> tuple[TaskRecord, ...]:
        """Interrupt leftover unfinished tasks once, after ownership was acquired."""
        return await recover_unfinished(self._uow_factory, self._clock)

    async def mark_running(self, execution: TaskExecution) -> None:
        record = execution.record
        started = record.start(self._clock())
        await self.write(
            execution,
            lambda journal: journal.transition(
                started,
                expected_state=record.state,
                expected_version=record.version,
                event=TaskEventDraft(event_type=TaskEventType.STARTED, timestamp=started.updated_at, payload={}),
            ),
        )
        execution.record = started
        logger.info("task started id=%s kind=%s", started.task_id.value, started.kind.value)

    async def finish(
        self,
        execution: TaskExecution,
        *,
        succeeded: bool,
        started: bool,
        cancelled: bool,
        result: TaskResult,
        failure: TaskError | None,
    ) -> None:
        outcome: TaskOutcome | None = None
        if not started and not cancelled:
            # The running-state commit failed: leave the record for recovery.
            execution.journal_failure = execution.journal_failure or TaskJournalError(
                "cannot persist the running state; the task was left unfinished for recovery"
            )
        else:
            try:
                outcome = await self.protected(
                    self.finalize(execution, succeeded=succeeded, result=result, failure=failure)
                )
            except TaskJournalError as exc:
                execution.journal_failure = exc
        if outcome is None:
            outcome = TaskOutcome(record=execution.record, result=None)
        terminal = execution.record
        if cancelled:
            logger.info("task cancelled id=%s kind=%s", terminal.task_id.value, terminal.kind.value)
        elif failure is not None:
            logger.warning(
                "task failed id=%s kind=%s code=%s",
                terminal.task_id.value,
                terminal.kind.value,
                failure.code,
            )
        else:
            logger.info(
                "task finished id=%s kind=%s state=%s",
                terminal.task_id.value,
                terminal.kind.value,
                terminal.state.value,
            )
        self._release(execution.record.task_id)
        if not execution.done.done():
            execution.done.set_result(outcome)

    async def ensure_finished(self, execution: TaskExecution) -> None:
        """Finish a worker that was cancelled before its body ever ran."""
        if execution.done.done():
            return
        logger.info(
            "task finalized id=%s kind=%s cancelled_before_start=1",
            execution.record.task_id.value,
            execution.record.kind.value,
        )
        try:
            outcome = await self.protected(self.finalize(execution, succeeded=False, result=None, failure=None))
        except TaskJournalError as exc:
            execution.journal_failure = exc
            outcome = TaskOutcome(record=execution.record, result=None)
        self._release(execution.record.task_id)
        if not execution.done.done():
            execution.done.set_result(outcome)

    async def finalize(
        self,
        execution: TaskExecution,
        *,
        succeeded: bool,
        result: TaskResult,
        failure: TaskError | None,
    ) -> TaskOutcome:
        now = self._clock()

        async def operation(uow: TaskUnitOfWorkProtocol) -> TaskOutcome:
            # Re-read inside the write transaction: a cancellation delivered
            # right after the running-state commit must not cause a conflict.
            journal = uow.tasks
            current = await journal.get(execution.record.task_id)
            if current.state.terminal:
                return TaskOutcome(record=current, result=None)
            return await self._handlers.persist(
                uow,
                execution=execution,
                current=current,
                succeeded=succeeded,
                result=result,
                failure=failure,
                now=now,
            )

        try:
            outcome = await self.write_uow(execution, operation)
            execution.record = outcome.record
            return outcome
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            raise TaskJournalError(
                f"cannot persist the terminal state of task {execution.record.task_id.value}; "
                f"the unfinished record is left for recovery ({type(exc).__name__})"
            ) from exc

    async def protected[T](self, operation: Coroutine[Any, Any, T]) -> T:
        """Run terminal cleanup shielded from cancellation, with a hard deadline."""
        task = asyncio.create_task(operation)
        deadline = asyncio.get_running_loop().time() + self._cleanup_timeout
        while True:
            remaining = deadline - asyncio.get_running_loop().time()
            if remaining <= 0:
                task.cancel()
                with contextlib.suppress(BaseException):
                    await task
                raise TaskJournalError("timed out while writing the terminal task state")
            try:
                return await asyncio.wait_for(asyncio.shield(task), remaining)
            except TimeoutError:
                task.cancel()
                with contextlib.suppress(BaseException):
                    await task
                raise TaskJournalError("timed out while writing the terminal task state") from None
            except asyncio.CancelledError:
                if task.done():
                    return task.result()
                # The worker is already being cancelled; the write must finish.
                continue

    async def write_uow[T](
        self,
        execution: TaskExecution,
        operation: Callable[[TaskUnitOfWorkProtocol], Awaitable[T]],
    ) -> T:
        async with execution.write_lock, self._uow_factory() as uow:
            result = await operation(uow)
            await uow.commit()
            return result

    async def write[T](
        self,
        execution: TaskExecution,
        operation: Callable[[TaskJournalProtocol], Awaitable[T]],
    ) -> T:
        return await self.write_uow(execution, lambda uow: operation(uow.tasks))


__all__ = ["TaskLifecycle"]
