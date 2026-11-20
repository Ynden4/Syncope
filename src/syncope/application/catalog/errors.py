"""Errors of the catalog ingestion service (ADR-0027).

Per-file failures derive from `CatalogFileError` and are converted to bounded
diagnostics with the scan continuing. Transport/session loss and configuration
errors are not swallowed per file.
"""

from syncope.application.errors import ApplicationError


class CatalogError(ApplicationError):
    """Root error of catalog ingestion."""


class CatalogFileError(CatalogError):
    """Expected failure of one file; the scan records it and continues."""


class CatalogSourceChangedError(CatalogFileError):
    """The observed file no longer matches the size/mtime seen during enumeration."""


class CatalogOversizedFileError(CatalogFileError):
    """The file exceeds the configured temporary-file limit."""


class CatalogQuotaError(CatalogFileError):
    """The shared temporary cache budget cannot admit the file."""


class CatalogUnsafePathError(CatalogFileError):
    """A path failed the transport's resolved-containment or link checks."""


class CatalogReadError(CatalogFileError):
    """A local read or metadata/hash preparation failed for one file."""


class CatalogPartialReadLimitError(CatalogFileError):
    """The partial Android metadata budget was exhausted for one file."""


class CatalogPartialReadUnsupportedError(CatalogFileError):
    """The Android transport cannot serve the range reads required in partial mode."""


class CatalogTransportError(CatalogError):
    """The transport session itself is lost; the whole task must fail."""
