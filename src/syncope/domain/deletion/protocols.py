"""Port contracts for the deletion service (Omni-Delete, ADR-0011)."""

from typing import Protocol

from syncope.domain.deletion.models import DeletionPlan


class TrackDeleterProtocol(Protocol):
    """Contract of the service that executes a `DeletionPlan`.

    DB marking and playlist write serialization belong to the implementing
    application service; locking of playlist files is an infra concern.
    """

    async def delete(self, plan: DeletionPlan) -> None:
        """Execute the plan, updating the status of each step record."""
        ...
