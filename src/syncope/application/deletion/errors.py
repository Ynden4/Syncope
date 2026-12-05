"""Typed deletion failures with stable CLI codes."""

from __future__ import annotations

from syncope.exceptions import ApplicationError


class DeletionError(ApplicationError):
    """Root error of the deletion application slice."""

    code = "deletion_failed"


class DeletionArtifactError(DeletionError):
    """A deletion payload is malformed, non-canonical or tampered with."""


class DeletionInvalidTargetError(DeletionError):
    code = "deletion_invalid_target"


class DeletionAmbiguousMatchError(DeletionError):
    code = "deletion_ambiguous_match"


class DeletionInvalidConfigError(DeletionError):
    code = "deletion_invalid_config"


class DeletionCoverageUnprovenError(DeletionError):
    code = "deletion_coverage_unproven"


class DeletionStalePlanError(DeletionError):
    code = "deletion_stale_plan"


class DeletionPlanNotFoundError(DeletionError):
    code = "deletion_plan_not_found"


class DeletionPlanStorageError(DeletionError):
    code = "deletion_plan_invalid"


class DeletionStepFailedError(DeletionError):
    code = "deletion_step_failed"


class DeletionStepUncertainError(DeletionError):
    code = "deletion_step_uncertain"


class DeletionStepTransitionError(DeletionError):
    code = "deletion_step_conflict"


class DeletionConfirmationRequiredError(DeletionError):
    code = "deletion_confirmation_required"


class DeletionPlanStartedError(DeletionError):
    code = "deletion_plan_started"


class DeletionPlanNotResumableError(DeletionError):
    code = "deletion_plan_not_resumable"


__all__ = [
    "DeletionAmbiguousMatchError",
    "DeletionArtifactError",
    "DeletionConfirmationRequiredError",
    "DeletionCoverageUnprovenError",
    "DeletionError",
    "DeletionInvalidConfigError",
    "DeletionInvalidTargetError",
    "DeletionPlanNotFoundError",
    "DeletionPlanNotResumableError",
    "DeletionPlanStartedError",
    "DeletionPlanStorageError",
    "DeletionStalePlanError",
    "DeletionStepFailedError",
    "DeletionStepTransitionError",
    "DeletionStepUncertainError",
]
