"""Windows path validation, handle pinning and safe filesystem primitives."""

from __future__ import annotations

from datetime import datetime
from pathlib import Path, PureWindowsPath

from syncope.domain.devices.errors import InvalidDeviceRootsError
from syncope.domain.devices.models import Device, DeviceKind, DeviceRoot, device_path, path_key
from syncope.domain.paths.errors import InvalidPathError
from syncope.domain.paths.models import CanonicalPath, DeviceLocation
from syncope.domain.paths.normalize import to_locations
from syncope.infra._namespace import contains_reserved_component
from syncope.infra.fs.errors import (
    DeviceAccessError,
    DeviceAlreadyExistsError,
    DeviceBoundaryError,
    DeviceExcludedPathError,
    DeviceIOError,
    DeviceNotADirectoryError,
    DeviceNotAFileError,
    DeviceNotFoundError,
    DevicePreconditionError,
    DeviceRootUnavailableError,
    DeviceUnsafePathError,
    WindowsDeviceError,
)
from syncope.infra.fs.windows import _win32


def translate_os_error(error: OSError, path: str) -> WindowsDeviceError:
    """Map an OS error to a typed transport error."""
    code = getattr(error, "winerror", None)
    if isinstance(error, FileNotFoundError) or code in (_win32.ERROR_FILE_NOT_FOUND, _win32.ERROR_PATH_NOT_FOUND):
        return DeviceNotFoundError(f"path does not exist: {path}")
    if isinstance(error, PermissionError) or code == _win32.ERROR_ACCESS_DENIED:
        return DeviceAccessError(f"access denied: {path}")
    if code in (_win32.ERROR_ALREADY_EXISTS, _win32.ERROR_FILE_EXISTS):
        return DeviceAlreadyExistsError(f"target already exists: {path}")
    return DeviceIOError(f"filesystem operation failed for {path} (code {code})")


def matching_root(device: Device, path: PureWindowsPath) -> DeviceRoot | None:
    """Return the longest configured root containing the path."""
    best: DeviceRoot | None = None
    best_length = -1
    for root in device.roots:
        root_path = PureWindowsPath(device_path(DeviceKind.WINDOWS, root.raw))
        if not path.is_relative_to(root_path):
            continue
        if len(root_path.parts) > best_length:
            best = root
            best_length = len(root_path.parts)
    return best


def is_excluded(device: Device, path: PureWindowsPath) -> bool:
    """Whether a path lies inside any configured excluded subtree."""
    return any(
        path.is_relative_to(PureWindowsPath(device_path(DeviceKind.WINDOWS, root.raw))) for root in device.excluded
    )


def validate_device_location(device: Device, location: DeviceLocation) -> PureWindowsPath:
    """Validate device ownership and managed boundaries for a direct file operation."""
    if location.device_id != device.device_id:
        raise DeviceBoundaryError("location belongs to another device")
    try:
        path = PureWindowsPath(device_path(DeviceKind.WINDOWS, location.raw_path))
    except (InvalidDeviceRootsError, InvalidPathError) as error:
        raise DeviceBoundaryError(str(error)) from error
    if contains_reserved_component(path):
        raise DeviceBoundaryError(f"location uses a reserved service namespace: {location.raw_path}")
    root = matching_root(device, path)
    if root is None:
        raise DeviceBoundaryError(f"location is outside managed roots: {location.raw_path}")
    if is_excluded(device, path):
        raise DeviceExcludedPathError(f"location is excluded: {location.raw_path}")
    if path == PureWindowsPath(device_path(DeviceKind.WINDOWS, root.raw)):
        raise DeviceBoundaryError("a file operation cannot target a managed root")
    return path


def canonical_paths(device: Device, canonical: CanonicalPath) -> tuple[PureWindowsPath, ...]:
    """Expand a canonical path into every non-excluded physical mirror in the slot."""
    if not any(root.slot == canonical.slot for root in device.roots):
        raise DeviceBoundaryError(f"unknown library slot: {canonical.slot}")
    try:
        locations = to_locations(canonical, device)
    except InvalidPathError as error:
        raise DeviceBoundaryError(str(error)) from error
    paths = tuple(PureWindowsPath(device_path(DeviceKind.WINDOWS, location.raw_path)) for location in locations)
    for path in paths:
        if contains_reserved_component(path):
            raise DeviceBoundaryError(f"canonical path uses a reserved service namespace: {path}")
    allowed = tuple(path for path in paths if not is_excluded(device, path))
    if not allowed:
        raise DeviceExcludedPathError(f"canonical path is entirely excluded: {canonical.slot}/{canonical.path.value}")
    return allowed


def all_scan_roots(device: Device) -> tuple[PureWindowsPath, ...]:
    """Return all managed roots that are not excluded."""
    candidates = tuple(PureWindowsPath(device_path(DeviceKind.WINDOWS, root.raw)) for root in device.roots)
    for root in candidates:
        if contains_reserved_component(root):
            raise DeviceBoundaryError(f"managed root uses a reserved service namespace: {root}")
    roots = tuple(root for root in candidates if not is_excluded(device, root))
    if not roots:
        raise DeviceExcludedPathError("all device roots are excluded")
    return roots


def relevant_exclusions(device: Device, scope: tuple[PureWindowsPath, ...]) -> tuple[str, ...]:
    """Return configured exclusions that intersect the observed scope."""
    result: list[str] = []
    for root in device.excluded:
        excluded = PureWindowsPath(device_path(DeviceKind.WINDOWS, root.raw))
        if any(path.is_relative_to(excluded) or excluded.is_relative_to(path) for path in scope):
            result.append(root.raw)
    return tuple(result)


def local_path(local: Path) -> PureWindowsPath:
    """Validate a caller-supplied local path lexically."""
    raw = str(local)
    path = PureWindowsPath(raw)
    if not path.is_absolute() or ".." in path.parts or any(ord(char) < 32 for char in raw):
        raise DeviceBoundaryError("local path must be absolute and free of traversal or control characters")
    if str(path).startswith(("\\\\?\\", "\\\\.\\")):
        raise DeviceBoundaryError("Windows device namespaces are not supported")
    if contains_reserved_component(path):
        raise DeviceBoundaryError(f"local path uses a reserved service namespace: {raw}")
    return path


def path_sort_key(path: PureWindowsPath) -> str:
    """Deterministic platform-aware ordering key."""
    return path_key(DeviceKind.WINDOWS, str(path))


def _verify_final_path(handle: _win32.Handle, expected: PureWindowsPath) -> None:
    actual = _win32.final_path(handle)
    if _win32.comparable_path(actual) != _win32.comparable_path(expected):
        raise DeviceUnsafePathError(f"opened object does not match the requested path: {expected}")


def open_directory(path: PureWindowsPath) -> _win32.Handle:
    """Open a directory without following reparse points and prevent its rename/deletion."""
    try:
        handle = _win32.open_path(
            path,
            _win32.FILE_READ_ATTRIBUTES | _win32.SYNCHRONIZE,
            _win32.FILE_SHARE_READ | _win32.FILE_SHARE_WRITE,
            _win32.OPEN_EXISTING,
            _win32.FILE_FLAG_BACKUP_SEMANTICS | _win32.FILE_FLAG_OPEN_REPARSE_POINT,
        )
    except OSError as error:
        raise translate_os_error(error, str(path)) from error
    try:
        info = _win32.file_info(handle)
        if info.is_reparse_point:
            raise DeviceUnsafePathError(f"reparse point is not allowed: {path}")
        if not info.is_directory:
            raise DeviceNotADirectoryError(f"not a directory: {path}")
        _verify_final_path(handle, path)
        return handle
    except BaseException as error:
        _win32.close_quietly(handle)
        if isinstance(error, OSError):
            raise translate_os_error(error, str(path)) from error
        raise


def pin_directory(path: PureWindowsPath) -> list[_win32.Handle]:
    """Open the anchor and every component of a directory chain."""
    handles: list[_win32.Handle] = []
    pure = PureWindowsPath(path)
    anchor = PureWindowsPath(pure.anchor)
    try:
        handles.append(open_directory(anchor))
        current = anchor
        for part in pure.parts[1:]:
            current = current / part
            handles.append(open_directory(current))
        return handles
    except BaseException:
        _win32.close_all_quietly(handles)
        raise


def pin_device_root(root: PureWindowsPath) -> list[_win32.Handle]:
    """Pin a managed root, distinguishing a missing root from a missing child."""
    try:
        return pin_directory(root)
    except DeviceNotFoundError as error:
        raise DeviceRootUnavailableError(f"device root is unavailable: {root}") from error


def pin_below(root: PureWindowsPath, target: PureWindowsPath) -> list[_win32.Handle]:
    """Pin every component strictly below an already pinned root."""
    try:
        relative = target.relative_to(root)
    except ValueError as error:
        raise DeviceBoundaryError(f"path is outside its managed root: {target}") from error
    handles: list[_win32.Handle] = []
    current = root
    try:
        for part in relative.parts:
            current = current / part
            handles.append(open_directory(current))
        return handles
    except BaseException:
        _win32.close_all_quietly(handles)
        raise


def ensure_directory_chain(root: PureWindowsPath, parent: PureWindowsPath) -> list[_win32.Handle]:
    """Create missing directories below a pinned root and pin the resulting chain."""
    try:
        relative = parent.relative_to(root)
    except ValueError as error:
        raise DeviceBoundaryError(f"destination parent is outside its managed root: {parent}") from error
    handles: list[_win32.Handle] = []
    current = root
    try:
        for part in relative.parts:
            current = current / part
            try:
                handle = open_directory(current)
            except DeviceNotFoundError:
                try:
                    _win32.create_directory(current)
                except OSError as error:
                    if getattr(error, "winerror", None) not in (
                        _win32.ERROR_ALREADY_EXISTS,
                        _win32.ERROR_FILE_EXISTS,
                    ):
                        raise translate_os_error(error, str(current)) from error
                handle = open_directory(current)
            handles.append(handle)
        return handles
    except BaseException:
        _win32.close_all_quietly(handles)
        raise


def open_regular_file(
    path: PureWindowsPath,
    *,
    access: int,
    share: int,
    flags: int = 0,
) -> tuple[_win32.Handle, _win32.FileInfo]:
    """Open a non-reparse regular file and verify the opened object."""
    try:
        handle = _win32.open_path(
            path,
            access,
            share,
            _win32.OPEN_EXISTING,
            flags | _win32.FILE_FLAG_BACKUP_SEMANTICS | _win32.FILE_FLAG_OPEN_REPARSE_POINT,
        )
    except OSError as error:
        raise translate_os_error(error, str(path)) from error
    try:
        info = _win32.file_info(handle)
        if info.is_reparse_point:
            raise DeviceUnsafePathError(f"reparse point is not allowed: {path}")
        if info.is_directory or _win32.file_type(handle) != _win32.FILE_TYPE_DISK:
            raise DeviceNotAFileError(f"not a regular file: {path}")
        _verify_final_path(handle, path)
        return handle, info
    except BaseException as error:
        _win32.close_quietly(handle)
        if isinstance(error, OSError):
            raise translate_os_error(error, str(path)) from error
        raise


def open_device_file(
    device: Device,
    path: PureWindowsPath,
    *,
    access: int,
    share: int,
) -> tuple[_win32.Handle, _win32.FileInfo, list[_win32.Handle]]:
    """Open a file inside a device root while holding its directory chain.

    A missing child chain raises `DeviceNotFoundError`; a missing root raises
    `DeviceRootUnavailableError`, so callers can distinguish absence from an
    unavailable device.
    """
    root = matching_root(device, path)
    if root is None:
        raise DeviceBoundaryError(f"path is outside managed roots: {path}")
    root_path = PureWindowsPath(device_path(DeviceKind.WINDOWS, root.raw))
    chain = pin_device_root(root_path)
    try:
        chain.extend(pin_below(root_path, path.parent))
        handle, info = open_regular_file(path, access=access, share=share)
        return handle, info, chain
    except BaseException:
        _win32.close_all_quietly(chain)
        raise


def ensure_target_parent(device: Device, path: PureWindowsPath) -> list[_win32.Handle]:
    """Pin the device root and create/pin the target parent chain."""
    root = matching_root(device, path)
    if root is None:
        raise DeviceBoundaryError(f"target is outside managed roots: {path}")
    root_path = PureWindowsPath(device_path(DeviceKind.WINDOWS, root.raw))
    chain = pin_device_root(root_path)
    try:
        chain.extend(ensure_directory_chain(root_path, path.parent))
        return chain
    except BaseException:
        _win32.close_all_quietly(chain)
        raise


def ensure_local_parent(path: PureWindowsPath) -> list[_win32.Handle]:
    """Create and pin a local destination parent chain from the volume anchor."""
    anchor = PureWindowsPath(path.anchor)
    chain = pin_directory(anchor)
    try:
        chain.extend(ensure_directory_chain(anchor, path.parent))
        return chain
    except BaseException:
        _win32.close_all_quietly(chain)
        raise


def precondition_matches(info: _win32.FileInfo, size: int, modified_at: datetime) -> bool:
    """Compare observed file facts with a caller precondition."""
    return info.size == size and info.modified_at == modified_at


def precondition_error(path: PureWindowsPath) -> DevicePreconditionError:
    """Build the standard stale-precondition error."""
    return DevicePreconditionError(f"file no longer matches its observed state: {path}")
