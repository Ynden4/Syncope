"""Process-level adapters (single-executor OS lock)."""

from syncope.infra.proc.ownership import FileExecutorOwnership, InProcessExecutorOwnership, lock_path_for_url

__all__ = ["FileExecutorOwnership", "InProcessExecutorOwnership", "lock_path_for_url"]
