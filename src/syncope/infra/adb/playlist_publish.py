"""Android playlist replacement capability.

Stock ADB backends expose no guarded no-copy exact-destination rename primitive
with the required precondition semantics. This adapter therefore reports the
capability as unavailable instead of falling back to `cp`, `mv -f` or unlink;
apply leaves the pair blocked with `replace_unavailable` and never mutates the
existing playlist.
"""

from __future__ import annotations

from syncope.application.playlists.sync_models import (
    PlaylistPublishRejected,
    PlaylistReplaceRequest,
)
from syncope.domain.devices.scan import FilePrecondition
from syncope.domain.paths.models import DeviceLocation


class AdbPlaylistPublisher:
    """Safe refusal for Android until a verified rename-only backend exists."""

    async def supports(self, location: DeviceLocation) -> bool:
        del location
        return False

    async def read(
        self,
        location: DeviceLocation,
        expected: FilePrecondition,
        *,
        max_bytes: int,
    ) -> bytes:
        del location, expected, max_bytes
        raise PlaylistPublishRejected("Android playlist replacement is unavailable")

    async def replace(self, request: PlaylistReplaceRequest) -> None:
        del request
        raise PlaylistPublishRejected("Android playlist replacement is unavailable")


__all__ = ["AdbPlaylistPublisher"]
