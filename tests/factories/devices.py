"""Factories for device domain objects (`syncope.domain.devices`)."""

from syncope.domain.devices.models import Device, DeviceId, DeviceKind, DeviceRoot

WINDOWS_ROOT = r"C:\Music"
ANDROID_ROOT = "/storage/emulated/0/Music"


def make_device_id(value: str = "device-1") -> DeviceId:
    """Build a device id."""
    return DeviceId(value=value)


def make_root(raw: str = WINDOWS_ROOT, slot: str = "music") -> DeviceRoot:
    """Build a device root belonging to `slot`."""
    return DeviceRoot(raw=raw, slot=slot)


def make_windows_device(
    *,
    device_id: str = "pc",
    roots: tuple[DeviceRoot, ...] | None = None,
    target_root: DeviceRoot | None = None,
    excluded: tuple[DeviceRoot, ...] = (),
    name: str | None = None,
) -> Device:
    """Build a Windows device; the first root is the target one by default."""
    resolved_roots = (make_root(WINDOWS_ROOT),) if roots is None else roots
    resolved_target = resolved_roots[0] if target_root is None else target_root
    return Device(
        device_id=DeviceId(value=device_id),
        kind=DeviceKind.WINDOWS,
        roots=resolved_roots,
        target_root=resolved_target,
        excluded=excluded,
        name=name,
    )


def make_android_device(
    *,
    device_id: str = "phone",
    roots: tuple[DeviceRoot, ...] | None = None,
    target_root: DeviceRoot | None = None,
    excluded: tuple[DeviceRoot, ...] = (),
    name: str | None = None,
) -> Device:
    """Build an Android device; the first root is the target one by default."""
    resolved_roots = (make_root(ANDROID_ROOT),) if roots is None else roots
    resolved_target = resolved_roots[0] if target_root is None else target_root
    return Device(
        device_id=DeviceId(value=device_id),
        kind=DeviceKind.ANDROID,
        roots=resolved_roots,
        target_root=resolved_target,
        excluded=excluded,
        name=name,
    )
