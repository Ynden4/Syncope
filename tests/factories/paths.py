"""Factories for path domain objects (`syncope.domain.paths`)."""

from pathlib import PurePosixPath

from syncope.domain.devices.models import DeviceId
from syncope.domain.paths.models import CanonicalPath, DeviceLocation, RelativePath


def make_location(device_id: str = "pc", raw_path: str = r"C:\Music\Artist\song.mp3") -> DeviceLocation:
    """Build a raw location of a file on a concrete device."""
    return DeviceLocation(device_id=DeviceId(value=device_id), raw_path=raw_path)


def make_relative(value: str = "Artist/song.mp3") -> RelativePath:
    """Build a library-relative path (always POSIX-flavoured, device-independent)."""
    return RelativePath(value=PurePosixPath(value))


def make_canonical(slot: str = "music", path: str = "Artist/song.mp3") -> CanonicalPath:
    """Build a canonical (slot, relative path) identity."""
    return CanonicalPath(slot=slot, path=make_relative(path))
