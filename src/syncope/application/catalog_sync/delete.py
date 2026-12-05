"""Compatibility import for the planned ``sync.delete`` module path."""

from syncope.application.catalog_sync.delete_executor import (
    SyncDeleteExecutor,
    SyncDeleteFailedError,
    SyncDeleteUncertainError,
)

__all__ = ["SyncDeleteExecutor", "SyncDeleteFailedError", "SyncDeleteUncertainError"]
