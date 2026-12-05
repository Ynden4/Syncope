"""SQL persistence of automatic playlist discovery reports."""

from __future__ import annotations

from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from syncope.application.dto.tasks import TaskId, TaskKind, TaskState
from syncope.application.playlists.sync.codec import decode_discovery_proposal, encode_discovery_proposal
from syncope.application.playlists.sync.discovery import DiscoveryReport
from syncope.application.playlists.sync.errors import DiscoveryReportInvalidError
from syncope.db.models.playlist_discovery import PlaylistScanReportRow
from syncope.db.models.tasks import TaskJournalEventRow, TaskJournalRow


class SqlPlaylistDiscoveryRepository:
    """Persistence boundary for one successful discovery task; never commits."""

    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def save_discovery_report(self, task_id: TaskId, report: DiscoveryReport) -> None:
        """Store canonical proposal JSON rows for one successful discovery task."""
        if type(report) is not DiscoveryReport:
            raise DiscoveryReportInvalidError("only a DiscoveryReport can be persisted")
        await self._session.execute(delete(PlaylistScanReportRow).where(PlaylistScanReportRow.task_id == task_id.value))
        for proposal in report.proposals:
            artifact = encode_discovery_proposal(proposal)
            self._session.add(
                PlaylistScanReportRow(
                    task_id=task_id.value,
                    proposal_json=artifact,
                    score_bps=proposal.score_bps,
                    matched_by=proposal.matched_by,
                    status=proposal.status,
                )
            )
        await self._session.flush()

    async def get_discovery_report(self, task_id: TaskId) -> DiscoveryReport | None:
        """Read one successful discovery report and verify every stored row."""
        task = await self._session.get(TaskJournalRow, task_id.value)
        if task is None or task.kind != TaskKind.PLAYLIST_DISCOVER.value:
            return None
        if task.state != TaskState.SUCCEEDED.value:
            return None
        rows = (
            (
                await self._session.execute(
                    select(PlaylistScanReportRow)
                    .where(PlaylistScanReportRow.task_id == task_id.value)
                    .order_by(PlaylistScanReportRow.score_bps.desc(), PlaylistScanReportRow.proposal_json)
                )
            )
            .scalars()
            .all()
        )
        proposals = []
        for row in rows:
            try:
                proposal = decode_discovery_proposal(row.proposal_json)
            except DiscoveryReportInvalidError as exc:
                raise DiscoveryReportInvalidError(f"stored discovery proposal is invalid: {exc}") from exc
            if (
                proposal.score_bps != row.score_bps
                or proposal.matched_by != row.matched_by
                or proposal.status != row.status
            ):
                raise DiscoveryReportInvalidError("stored discovery proposal metadata does not match its payload")
            proposals.append(proposal)
        save = bool(task.context.get("save", False))
        summary = task.summary if isinstance(task.summary, dict) else {}
        event_payload = (
            await self._session.execute(
                select(TaskJournalEventRow.payload)
                .where(
                    TaskJournalEventRow.task_id == task_id.value,
                    TaskJournalEventRow.event_type == "succeeded",
                )
                .order_by(TaskJournalEventRow.sequence.desc())
                .limit(1)
            )
        ).scalar_one_or_none()
        if not isinstance(event_payload, dict):
            event_payload = {}
        complete = event_payload.get("complete", summary.get("complete", True))
        if type(complete) is not bool:
            raise DiscoveryReportInvalidError("stored discovery summary has an invalid complete flag")
        saved = event_payload.get("saved")
        if type(saved) is int and saved >= 0:
            saved_count = saved
        else:
            saved_count = sum(1 for proposal in proposals if proposal.status == "eligible") if save else 0
        return DiscoveryReport(
            proposals=tuple(proposals),
            saved_count=saved_count,
            complete=complete,
        )


__all__ = ["SqlPlaylistDiscoveryRepository"]
