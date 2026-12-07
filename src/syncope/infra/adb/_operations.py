"""File operations for the Android transport.

The implementation is split across local-backend, shared-support, read,
transfer and mutation modules; this module preserves the historical imports.
"""

from __future__ import annotations

from syncope.infra.adb._mutation_ops import link, remove
from syncope.infra.adb._operations_local import LocalFileBackend
from syncope.infra.adb._operations_support import _create_staging_directory
from syncope.infra.adb._read_ops import exists, read_slice
from syncope.infra.adb._transfer_ops import pull, push

__all__ = [
    "LocalFileBackend",
    "_create_staging_directory",
    "exists",
    "link",
    "pull",
    "push",
    "read_slice",
    "remove",
]
