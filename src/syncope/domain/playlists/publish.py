"""Domain contract for guarded playlist publication.

The transport-facing request is intentionally free of application models so that
infrastructure adapters depend only on domain types.
"""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass

from syncope.domain.devices.scan import FilePrecondition
from syncope.domain.paths.models import DeviceLocation
from syncope.domain.playlists.errors import InvalidPlaylistPublishRequestError
from syncope.domain.playlists.render import MAX_RENDER_BYTES

_DIGEST = re.compile(r"[0-9a-f]{64}")


def _require_digest(value: object, name: str) -> str:
    if not isinstance(value, str) or _DIGEST.fullmatch(value) is None:
        raise InvalidPlaylistPublishRequestError(f"{name} must be a lowercase SHA-256 digest")
    return value


@dataclass(frozen=True, slots=True)
class PlaylistReplaceRequest:
    """One guarded replacement request passed to a transport publisher."""

    location: DeviceLocation
    expected: FilePrecondition
    original_sha256: str
    output: bytes
    output_sha256: str

    def __post_init__(self) -> None:
        if type(self.location) is not DeviceLocation:
            raise InvalidPlaylistPublishRequestError("a replacement requires a device location")
        if type(self.expected) is not FilePrecondition:
            raise InvalidPlaylistPublishRequestError("a replacement requires a file precondition")
        _require_digest(self.original_sha256, "original digest")
        if not isinstance(self.output, bytes) or not self.output:
            raise InvalidPlaylistPublishRequestError("replacement output must be non-empty bytes")
        if len(self.output) > MAX_RENDER_BYTES:
            raise InvalidPlaylistPublishRequestError("replacement output exceeds the playlist byte limit")
        _require_digest(self.output_sha256, "output digest")
        if hashlib.sha256(self.output).hexdigest() != self.output_sha256:
            raise InvalidPlaylistPublishRequestError("replacement output digest does not match the bytes")


__all__ = ["PlaylistReplaceRequest"]
