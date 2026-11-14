# ADR-0023: Android device transport implementation and setup boundary

- **Status:** Accepted (amends [0008](0008-basedevice-adb-cache-pool.md), [0020](0020-domain-safety-and-identity.md), [0021](0021-android-transport-async-adbutils.md) and [0022](0022-filesystem-scan-contracts.md); amended 2026-11-03); application lifecycle clarified by [ADR-0026](0026-application-tasks-device-slice.md)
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
  v2 frames (`LIS2` dirs, `DNT2` entries and `LST2` lstat facts; `stat_v2` and
  `ls_v2` are required for library scans, while direct observations need only
  `stat_v2`). They walk every regular file, apply configured exclusions, preserve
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

## Amendment 2026-11-03 (pre-database correctness)

- `stat_v2` and `ls_v2` are negotiated separately. `stat` requires `stat_v2`;
  `listdir` requires `ls_v2`. The legacy 32-bit `LIST` response is never used as
  an equivalent observation. A missing profile raises an explicit unsupported
  capability error before a scan.
- Path prefix observations use bounded batches of numeric sync-v2 lstat calls,
  preserving request order. `ENOENT` is absence; `EACCES`/`EPERM` and other
  errno values are typed errors, never inferred from shell exit codes or
  localized stderr. Symlink checks cover every prefix.
- Directory enumeration returns entries plus an explicit coverage statement.
  A sync `DONE` proves only that the daemon finished writing; it does not prove
  that `opendir` and every `readdir` succeeded. Listings keep useful entries but
  are always marked incomplete and produce a scan issue. Entry-level errors are
  preserved as partial results. Root stat, `test -r`, a repeated LIST or a
  separate `ls >/dev/null` do not remove this restriction. No verified
  error-aware stock-Android enumerator exists, so library scans remain
  intentionally partial; an incomplete listing never proves deletion.
- A negative leaf observation re-checks the root mapping and the physical root
  object. A missing, replaced, symlinked or inaccessible root is an issue, not
  absence. The same check is used by `exists`, scoped scans and targeted
  snapshots.
- Exclusive publication opens the final name once with noclobber and keeps that
  descriptor through copy, timestamp and verification. The procedure runs in an
  inner `sh -c` so a failed `exec` does not terminate the status-reporting
  shell. The descriptor timestamp uses `touch -d @SECONDS - >&3`; numeric stat
  uses `/proc/$$/fd/3` because `/proc/self/fd/3` in a child command refers to
  the child and the shell's descriptor is close-on-exec. The final path must
  still be a non-symlink with the same dev/ino and expected size/mtime;
  otherwise the result is an uncertain mutation, not success. No path-based
  touch follows the open. Shell here-documents are not used because they do not
  return an exit status through the shell-v2 transport.
- The capability probe runs that exact primitive in an owned probe directory
  and checks an existing regular target, a symlink target, unchanged foreign
  content/mtime and the real `mtime=0` value. Replacement after open is covered
  by the deterministic test suite. If the target filesystem denies symlink
  creation to the transport (Android emulated storage), the symlink case is not
  applicable and is skipped; the regular-target and mtime checks still gate
  publication. If the safe descriptor fallback is not verified, publication
  uses only a verified hard link; otherwise it fails before creating the final
  target.
- Cancellation or transport failure after possible creation keeps
  `AdbUncertainMutationError`; cleanup removes only owned staging objects and
  never the final path, which may already belong to a foreign file. Cancellation
  while the staging directory is being created best-effort removes that owned
  candidate before re-raising, so an interrupted upload does not leave a
  `.syncope-<32 hex>` directory behind.
- Reserved service names are skipped during enumeration and rejected for direct
  user paths and managed roots. A single adapter coordination lock serializes
  scans, targeted observations, mutations and probes.

## Consequences

ADR-0026 lazily constructs one Android transport lease for an allowed read-only
scan using frozen device/ADB options. Registry/history commands do no ADB I/O
and make no online/offline claim. A returned incomplete library scan is recorded
as `succeeded` with `complete=false` (CLI partial exit code), not failed or proof
of deletion. This does not remove the incomplete-listing or TOCTOU restrictions,
invoke setup automatically, or add music ingestion/file mutations.

**Benefits:**

- The domain receives uniform observations with explicit completeness and
  numeric facts, including sizes above 4 GiB.
- File transfers preserve mtimes in both directions and never overwrite an
  existing destination.
- Connectivity setup is auditable and separate from file operations.

**Trade-offs:**

- `stat_v2` is required for direct observations and `ls_v2` for library scans;
  older devices fail closed with an explicit unsupported capability instead of
  silently using legacy 32-bit fields, naive time or an unconfirmed listing.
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
