"""Domain publication contract independent of application models."""

from __future__ import annotations

import hashlib
from datetime import UTC, datetime

import pytest

from syncope.domain.devices.models import DeviceId
from syncope.domain.devices.scan import FilePrecondition
from syncope.domain.paths.models import DeviceLocation
from syncope.domain.playlists.errors import (
    InvalidPlaylistPublishRequestError,
    PlaylistPublishRejected,
    PlaylistPublishUncertain,
)
from syncope.domain.playlists.publish import PlaylistReplaceRequest
from syncope.exceptions import DomainError


def _request(*, output: bytes = b"#EXTM3U\nA\n", digest: str | None = None) -> PlaylistReplaceRequest:
    return PlaylistReplaceRequest(
        location=DeviceLocation(DeviceId("pc"), r"C:\Music\Mix.m3u8"),
        expected=FilePrecondition(size=10, modified_at=datetime.now(UTC)),
        original_sha256="a" * 64,
        output=output,
        output_sha256=digest or hashlib.sha256(output).hexdigest(),
    )


def test_valid_request_is_accepted() -> None:
    assert _request().output == b"#EXTM3U\nA\n"


def test_rejects_mismatched_output_digest() -> None:
    with pytest.raises(InvalidPlaylistPublishRequestError):
        _request(digest="b" * 64)


def test_rejects_empty_output() -> None:
    with pytest.raises(InvalidPlaylistPublishRequestError):
        _request(output=b"")


def test_publish_errors_are_domain_errors() -> None:
    assert issubclass(PlaylistPublishRejected, DomainError)
    assert issubclass(PlaylistPublishUncertain, DomainError)
