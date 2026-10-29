# ADR-0023: Android device transport implementation and setup boundary

- **Status:** Accepted (amends [0008](0008-basedevice-adb-cache-pool.md), [0020](0020-domain-safety-and-identity.md), [0021](0021-android-transport-async-adbutils.md) and [0022](0022-filesystem-scan-contracts.md))
- **Date:** 2026-10-29
- **Source:** implementation of `infra/adb` and the reusable Windows local backend

## Context

ADR-0021 selected `async_adbutils` but left its call-level surface open. The
library's high-level operations are not suitable as contract implementations:
`Sync.stat` uses legacy 32-bit fields and naive local time, `Sync.push` sends
the current time and reads local files synchronously, `pull_file` uses `wb` and
does not preserve mtimes, and `_safe_connect` can start the `adb` CLI as a side
effect. The Android transport needs numeric observations, explicit connection
ownership, no-overwrite publication, preserved timestamps and an explicit
connectivity setup path.

## Decision

- **Transport boundary.** `AndroidDevice` implements `BaseDevice` on a narrow
  typed gateway (`infra/adb/_client.py`). The gateway implements the minimal
  sync and shell frames it needs over `async_adbutils` connections. It does not
  use `AdbDevice.push`, `Sync.push`, `Sync.pull_file` or the CLI fallback. Each
  shell/sync call owns one socket and closes it in `finally`; a semaphore bounds
  concurrent sessions. There is no long-lived shared stream and no automatic
  retry of mutations.
- **Setup boundary.** `scripts/adb_setup.py` is the only component that invokes
  platform-tools `adb`. It uses argument lists with `shell=False`, finite
  timeouts, explicit serials when several devices are present, an interactive
  pairing code passed on stdin (never argv or logs), separate pairing and
  connection addresses, and an explicit `usb-tcpip` action requiring `--yes`
  plus a `usb` action to return to USB. It never downloads adb, never runs
  `kill-server` and never binds a public address. File operations do not import
  or run this script.
- **Windows local backend.** Safe local primitives were extracted to
  `infra/fs/windows/` and are shared by the filesystem and Android adapters:
  checked source handles, pinned directory chains, unique temporary files,
  timestamp set/read-back, flush, no-replace publication and owned-temp
  cleanup. `WindowsDevice` remains the public adapter in
  `infra/fs/windows_device.py`.
- **Configured namespace and root aliases.** Every configured root is resolved
  once per adapter session (`/sdcard/Music` ->
  `/storage/emulated/0/Music`), and observations remain in configured path
  space. A changed physical mapping is an error and requires a new adapter.
  Containment is checked component-wise; links inside managed trees are
  rejected. The unavoidable external TOCTOU race without a device helper is
  accepted and not described as an atomic conditional operation.
- **Time profile.** Android observations and writes use whole UTC epoch
  seconds. Conversions use integer arithmetic only; `mtime=0` is a real
  timestamp, never absence. `pull` writes the authoritative remote mtime to the
  local temporary file and verifies read-back before publication. `push`
  normalizes the source mtime to the declared profile, sets it on staging and
  the final file, and fails rather than reporting success if read-back differs.
  Source preconditions remain exact in the source's own observation profile.
- **No-overwrite publication.** Existing destinations are never replaced.
  Atomic hard-link publication is used when a probe on the target filesystem
  confirms no-replace semantics. Otherwise a probed exclusive creation
  (`set -C`) followed by a copy through the already-open descriptor is used.
  The fallback is explicitly non-atomic: an interrupted copy can leave a
  partial new file. If neither method is verified, `push` fails before creating
  the destination. A disconnect or cancellation after exclusive creation
  reports an uncertain mutation outcome; callers must run a targeted
  observation instead of retrying blindly.
- **Observations and preconditions.** Scans and snapshots use the 64-bit sync
  v2 frames (`LIS2` dirs, `DNT2` entries and `LST2` lstat facts; `stat_v2` is
  required). They walk every regular file, apply configured exclusions, preserve
  mirrored roots and fall back to nested roots only when a covering walk was
  incomplete. Transport failures keep already found entries, add an issue, stop
  further commands and never yield a complete result. Targeted snapshots keep
  absent requested paths in scope. The ADB sync path field is limited to 1024
  bytes; longer direct operations fail closed with `AdbConfigurationError`
  before creating remote parents.
- **Errors.** The adapter exposes configuration, boundary, unsafe, not-found,
  access, already-exists, precondition, transport/offline/unauthorized,
  timeout/protocol, unsupported capability and uncertain-mutation errors.
  Android and transport failures never become `WindowsDeviceError`; local
  Win32 failures are translated at the transfer boundary.

## Consequences

**Benefits:**

- The domain receives uniform observations with explicit completeness and
  numeric facts, including sizes above 4 GiB.
- File transfers preserve mtimes in both directions and never overwrite an
  existing destination.
- Connectivity setup is auditable and separate from file operations.

**Trade-offs:**

- `stat_v2` is required; older devices fail closed with an explicit unsupported
  capability instead of silently using legacy 32-bit fields or naive time.
- Remote paths longer than the ADB sync limit (1024 bytes) are rejected before
  mutation; supporting them would require a separate shell-based transfer mode.
- External TOCTOU races remain possible without an Android helper or root.
- The exclusive-publication fallback can expose a partial file to concurrent
  readers and cannot be rolled back automatically.
- Version evidence: `async_adbutils` 0.1.1 is the tested client. The opt-in
  hardware suite was run against an Android 15 emulator (SDK 35) with
  `/sdcard`: sync v2 framing, exclusive fallback on FUSE, special filenames,
  sparse >4 GiB observations, long-path batching, surrogate-name rejection
  and concurrent transfers were exercised. Removable filesystems and
  other vendor builds still require their own hardware run.
