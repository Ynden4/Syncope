"""Errors of catalog ingestion values."""

from syncope.exceptions import DomainError


class InvalidCatalogObservationError(DomainError):
    """Raised when a catalog file observation or diagnostic is inconsistent."""
