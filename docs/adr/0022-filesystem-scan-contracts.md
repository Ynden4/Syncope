# ADR-0022: Filesystem scan contracts, progress and Win32 safety

- **Status:** Accepted (amends 0008 and 0020; defines the implemented `infra/fs` transport)
- **Date:** 2026-10-26
- **Source:** `docs/базовая концепция.txt` (RU), §1, §4.3; implementation of `WindowsDevice`

## Context

`BaseDevice` originally returned materialized location sequences and its `scan`
accepted a `RelativePath`, which does not identify a library slot. The port also
had no progress contract, no explicit partial-result representation and no way
to pass observed file state into upload, download or delete operations. At the
same time ADR-0020 requires resolved containment, rejection of links and
replacement-race protection, while ADR-0002 requires blocking filesystem work
to stay off the event loop.

The initial `WindowsDevice` was a scaffold. There were no production callers,
so the port could be changed without a compatibility layer or data migration.

## Decision

- `BaseDevice.scan` takes a `CanonicalPath` and observes the corresponding
  subtree in every root of its slot. `full_scan` observes all managed roots,
  never arbitrary disks.
- Scans return `ScanResult`: found locations plus `ScanIssue` values and a
  derived completeness flag. Individual unreadable subtrees are reported and
  do not abort other branches. An incomplete result is never evidence that
  files were deleted. Invalid requests and direct operations outside managed
  roots remain exceptions.
- Snapshots return `SnapshotResult` and keep the existing `DeviceSnapshot`
  coverage model. A scoped snapshot of one canonical folder has its own scope,
  so an unsafe sibling does not prevent a complete observation of that folder.
  Targeted snapshots keep absent requested paths in `LOCATIONS` scope.
  Incomplete snapshots remain unusable for comparison and destructive
  synchronization decisions.
- Excluded folders are skipped by walks and rejected by direct operations.
- Scan progress is an optional async callback. Events carry a phase, monotonic
  directory/file/issue counters, the current root/path and final completeness.
  There is no pre-count pass and no promised percentage. Workers coalesce
  updates; callbacks run sequentially on the event loop. A callback failure
  stops the operation.
- `FilePrecondition` is mandatory for `push`, `pull` and `remove`; it is
  checked against the actually opened source or target handle. Existing
  destinations are never overwritten.
- Win32 safety is implemented with a small lazy `ctypes` layer. Directory
  chains are pinned with handles that deny deletion/renaming, reparse points
  are rejected and final paths are verified. Upload/download write a unique
  temporary file in the checked target directory and publish it with a
  no-replace rename. Deletion is performed through the verified handle.
- Walks run in worker threads under an `asyncio.TaskGroup` with bounded
  concurrency. Child directories are pinned before `Path.walk` descends, so a
  replacement cannot redirect the walk. Overlapping roots use the broadest
  walk first; a nested root is re-walked only when the covering walk reported
  issues, so an inaccessible parent cannot hide it during normal operation.
  Progress delivery never uses an unbounded cross-thread queue. Cancellation
  sets a cooperative stop event and waits for executor threads to finish; a
  blocking OS call still may not be interruptible immediately.

## Consequences

**Benefits:**

- Users can see ongoing scan activity without blocking the event loop.
- Partial results remain useful for display and diagnostics while completeness
  is explicit and safe synchronization decisions are protected.
- Direct file mutations verify the same object they act on and refuse links,
  junctions, excluded paths and existing destinations.
- Folder-scoped snapshots support future single-folder synchronization without
  silently treating inaccessible siblings as deleted.

**Trade-offs:**

- The Windows adapter is intentionally Windows-only; other platforms fail
  explicitly rather than falling back to path-based checks.
- Pinning directory chains consumes handles for the duration of a walk and can
  temporarily prevent other processes from renaming or deleting those folders.
- Rejecting all reparse points makes snapshots incomplete for trees containing
  junctions or cloud placeholder reparse points; this is a deliberate safety
  choice.
- Snapshot completeness is observation coverage, not an atomic point-in-time
  view. Size and modification time are not content authentication.
- A worker blocked inside a system call may outlive cancellation until the call
  returns; cleanup waits for it but cannot preempt it without process isolation.
