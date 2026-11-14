# ADR-0022: Filesystem scan contracts, progress and Win32 safety

- **Status:** Accepted (amends 0008 and 0020; defines the implemented `infra/fs` transport; amended 2026-11-03); application lifecycle clarified by [ADR-0026](0026-application-tasks-device-slice.md)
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

## Amendment 2026-11-03 (pre-database correctness)

- Cancellation is never swallowed by progress cleanup. `ProgressRelay.close()`
  waits for its callback task with `shield`, remembers a caller cancellation and
  raises it after the task finishes; `abort()` suppresses callback errors but
  restores cancellation. A failed progress callback is re-raised by `close()`.
- `shutdown_executor()` waits for worker threads through `shield`, records a
  cancellation that arrives during cleanup and raises it after resources are
  released. A cleanup error is suppressed when a primary error is already
  propagating. Workers are still always awaited; cancellation does not prove
  that an in-flight OS call has stopped. After a cancelled mutation callers must
  re-observe the target: the adapter cannot know whether the blocking call
  completed and never rolls back automatically.
- A targeted scan shares one stop event between the worker and the progress
  relay. `run_blocking` accepts an explicit stop event for that purpose.
- Every requested managed root is checked independently, even when a successful
  parent walk covers its tree. The parent walk is not repeated; the nested root
  is pinned/verified without a second traversal. A missing nested root is an
  issue, not silent absence.
- Outgoing canonical joins must remain owned by the root they joined under. If a
  deeper root would change the slot or relative path, `InvalidPathError` is
  raised instead of silently filtering that mirror. Ordinary non-overlapping
  mirrors are preserved; Windows comparison uses platform case semantics while
  `CanonicalPath` itself stays case-sensitive.
- The service namespace (`.syncope-<32 hex>` upload directories,
  `.syncope-probe-<32 hex>` probe directories and `.syncope-<32 hex>.tmp` local
  temp files) is reserved. Scans skip exact matches as an explicit system
  coverage boundary; direct user paths and managed roots that collide are
  rejected. Unrelated `.syncope-*` names remain user data.
- Each adapter owns one coordination lock shared by observations, scans and
  mutations/probes, so a scan cannot observe a partial fallback target and a
  mutation waits for an observation. The lock does not coordinate separate
  processes or independent adapters; a device descriptor has one owning adapter
  per active scan lease under ADR-0026. That slice also prevents overlapping
  scans of one device in a manager and takes executor ownership per database;
  neither mechanism coordinates independent applications using other databases.
- Fallback publication without hard links can expose a partial final target to
  another process; the adapter lock only serializes its own operations.
- Adversarial Windows check (2026-11-03): this build allowed renaming a
  directory while its pinning handle was open. The primitive is reproducible,
  but it is not claimed as an exploitable vulnerability and no handle-relative
  containment fix is included here. The adapter therefore does not advertise
  rename containment; resolving this requires a separate change (for example
  handle-relative opens) before mutation guarantees are strengthened. The
  integration test is marked xfail and documents the current limitation.

## Consequences

ADR-0026 consumes `full_scan` without music filtering or catalog writes. The
application's lightweight progress callback only updates a latest-value buffer;
presenter failures are isolated outside the transport callback. Task success is
decided after `ScanResult` returns, independently of completeness and callback
phase. No Windows containment/mutation guarantee is strengthened by this use case.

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
