"""Matching domain errors."""

from syncope.exceptions import DomainError


class InvalidMatchEvidenceError(DomainError):
    """Raised when match evidence is empty or contains duplicate rule kinds."""


class InvalidMatchReportError(DomainError):
    """Raised when a match report contradicts its own candidate set."""
