# ADR-0026: Application Tasks, Durable Journal and Read-Only Device Slice

- **Status:** Accepted (implements the first application slice; amends [ADR-0018](0018-db-top-level-layer.md), [ADR-0024](0024-database-schema-and-query-semantics.md); clarifies [ADR-0001](0001-headless-core-telegram-ui.md), [ADR-0002](0002-async-first-runtime.md), [ADR-0005](0005-yaml-config-source-of-truth.md), [ADR-0013](0013-i18n-fluent.md), [ADR-0020](0020-domain-safety-and-identity.md), [ADR-0022](0022-filesystem-scan-contracts.md), [ADR-0023](0023-android-transport-implementation.md), [ADR-0025](0025-config-schema-and-atomic-updates.md); amended by [ADR-0027](0027-music-catalog-ingestion-slice.md))
- **Date:** 2026-11-14
- **Source:** agreed plan `.kilo/plans/1794486504329-application-tasks-device-slice.md`; current application/DB/bootstrap/CLI implementation

## Context

The domain, Windows and Android transports, database, configuration and logging
runtime exist. The first application path connects them without introducing
music identification or destructive operations:

`CLI -> application -> Windows/Android full_scan -> progress -> SQLite journal -> result`.

The device catalog here means a registry of configured devices, not the music
database. Execution success must not be confused with observation completeness.
The journal must survive process loss, but durable task records do not imply a
daemon, automatic retries or durable full scan results.

## Decision

### Boundaries and dependency direction

- `application/tasks` owns task execution, state transitions, cancellation and
  recovery; `application/devices` builds registry cards with historical scans.
  Immutable task/device DTOs and versioned payload serialization live in
  `application/dto`. Clock, ID factory, journal/UoW factory, registry, transport
  provider and executor ownership have replaceable contracts.
- Application imports neither SQLAlchemy nor concrete transports or CLI code.
  `db` implements application-owned journal/UoW contracts and maps application
  DTOs. This explicitly amends ADR-0018's blanket ban on `db -> application`:
  persistence may depend on application contracts, DTOs and their errors, not
  task-manager orchestration. Domain does not acquire ORM or application types
  merely to reuse the existing domain UnitOfWork protocol.
- `SqlUnitOfWork.tasks` shares the existing transaction boundary with
  `tracks`/`playlists`; repositories never commit. This scan use case does not
  read or write music catalog rows. Future mutations need their own atomic
  intent/step design; this journal is not a resumable mutation workflow.
- No generic workflow framework, distributed queue, outbox or event bus is
  introduced. Runtime workers are owned by a manager, not a global singleton;
  per-device exclusion and an optional execution limit are local policies.

### Task lifecycle and observation semantics

The first and only task kind is `device_scan`. Task IDs are opaque; timestamps
are timezone-aware UTC, record versions support conditional transitions, and
the current serialized payload version is `1`.

| From | To | Meaning |
| --- | --- | --- |
| `pending` | `running` | Start state committed before transport acquisition/I/O |
| `pending` | `cancelled` | Cancellation before execution |
| `running` | `succeeded`, `failed`, `cancelled` | Application records the execution outcome |
| `pending`, `running` | `interrupted` | Recovery after executor loss only |

Terminal states are immutable. The application decides the outcome after the
transport returns or raises, never from a terminal `ScanProgress` callback.
`succeeded` means a `ScanResult` was returned; `complete` is independent and is
`null` until a summary exists. `succeeded` with `complete=false` is a useful
partial/warning result, not a failed task. Android library enumeration remains
conservatively partial under ADR-0023; the slice does not strengthen transport
coverage or path/mutation safety guarantees.

The manager exposes `submit_scan`, `get`, `list_tasks`, `journal`,
`request_cancellation`, `await_result` and `shutdown`. `TaskOutcome.result`
contains the full in-memory `ScanResult` for the executing application caller.
Entries are never journaled or retrievable after CLI exit; summary/history
commands do not reconstruct a file list.

### Durable journal and transaction ordering

- Migration `0002_task_journal.py` (revision `0002`, after `0001`) adds
  `task_journal` and `task_journal_events` without changing existing migrations
  or track/playlist tables. The current row stores kind, device ID, state,
  state version, payload version, lifecycle timestamps, context, progress,
  summary and structured error.
- Context contains the selected device identity/name/kind, full-root scope,
  root/slot mapping, exclusions, effective worker/progress/ADB options and
  configuration fingerprint. It is not a full `AppConfig` or secret store.
  There is no FK to YAML devices, so history survives removal/renaming of a
  configured device.
- Events store creation, start, cancellation requests, terminal outcomes and
  interruption with a per-task monotonic sequence and unique
  `(task_id, sequence)`. Final diagnostics live in the summary/error, not one
  event per observed file. State plus its event are one transaction; updates
  check expected state/version. Lists use newest-first keyset pagination on
  `(created_at, task_id)`; events use ascending sequence.
- `pending` is committed before scheduling the worker; `running` is committed
  before transport acquisition and `full_scan`. External I/O never holds a
  SQL transaction open. Every progress/transition write uses a short UoW;
  concurrent asyncio tasks never share an `AsyncSession`. Commit is explicit
  and rollback/cleanup semantics of ADR-0024 remain unchanged.
- Progress uses monotonic files/directories/issues counters, not a guessed
  percentage. Latest-value notifications coalesce intermediate updates;
  production journal writes are spaced at least one second apart. Presenter
  delivery is separate, so a slow or failed presenter does not block transport.
  The acceptance contract requires a terminal flush, including cancellation
  and failure paths, rather than relying on the last periodic update.
- Summaries keep total issue count, the first 100 diagnostics and dropped count.
  Diagnostic messages are capped at 300 characters; paths and structured error
  messages at 500. Control characters are escaped for presentation. Tracebacks
  and secrets must not be stored as user payloads; bounded text alone is not a
  secret-redaction guarantee for arbitrary third-party exceptions.
- Initial commit failure prevents transport startup. A durable-write failure
  during execution stops work and fails the CLI, never claims persisted
  success. If a terminal write cannot be saved, leave the unfinished record
  for recovery and report a journal error explicitly.
- No automatic history deletion is implemented. Retention/export policy is
  deferred; unbounded database growth is an acknowledged operational risk.

### Ownership, cancellation and recovery

One executor process owns one file-backed SQLite database. The composition
root takes `ExecutorOwnershipProtocol` ownership before recovery and retains
it until workers finish shutting down. `FileExecutorOwnership` locks a
sidecar of the canonical database path using an OS lock (Windows byte-range
lock or POSIX flock). A lock file's existence proves nothing; the file is not
deleted, and process death releases OS ownership. A second executor fails busy
before task creation. This policy is outside the application manager and is
replaceable, not a distributed-execution contract.

After acquiring ownership, recovery atomically converts all leftover
`pending`/`running` rows to `interrupted`, with an event and `executor_lost`
reason. Nothing is automatically resumed or retried; another scan has a new
task ID. Read commands acquire no executor lock and run no recovery, so they
can observe another process's live work.

Cancellation is idempotent and local to the owner manager. Ctrl+C requests
worker cancellation and waits for transport cleanup; `CancelledError` is not
an ordinary failure. Terminal journal cleanup is shielded and bounded (current
default: 10 seconds). Completion/cancellation must resolve through one
serialized durable terminal transition; a committed result is never rewritten.
Transport cleanup retains its existing limitations: a blocking Windows system
call cannot necessarily be preempted immediately. There is no separate CLI
remote-cancel command, IPC, daemon or execution surviving process exit.

### Frozen YAML registry and transports

- YAML remains the device source of truth. Bootstrap builds a read-only
  `YamlDeviceRegistry` from `devices.items` and manual directory pairs, using
  the existing domain device conversion/invariants. Cards include disabled
  devices, roots/slots/exclusions, options, platform/configuration launchability
  and the latest recorded scan with timestamps. A per-device layout error is
  displayed where possible, rather than requiring transport startup to browse.
- Registry views neither start ADB nor walk a disk. Reachability stays
  `unknown`: enabled, runnable or a previous success is not an online probe,
  and a previous failure is historical evidence only.
- Validate ID, enabled, configuration and platform before creating a task.
  Lazy transport construction is selected by `DeviceId`, not fixed `pc` and
  `phone` names. A connection/scan exception after startup is a typed failed
  task; a transport-returned partial result remains succeeded/partial.
- Each task calls `BaseDevice.full_scan(on_progress=...)` across all configured
  roots with existing exclusions. This observes transport files, not only
  music extensions. Subtree selection and batch scans are deferred.
- Effective options/root mapping are frozen at runtime startup; workers do
  not reread YAML. Manual edits affect the next process launch. Device CRUD,
  hot reload and playlist-pair detection are not part of this slice.
- Transport leases own cleanup using the concrete adapter's existing methods;
  no mandatory generic `BaseDevice.close` contract is added.

### CLI, bootstrap and schema lifecycle

The standard-library `argparse` entry point is `python -m syncope`, with an
optional global `--config PATH` before the command. No CLI framework is added.

| Command | Contract |
| --- | --- |
| `devices list` | Configured registry plus latest scan records, no transport I/O |
| `devices show DEVICE_ID` | Descriptor, configuration and historical scan |
| `scan DEVICE_ID` | Foreground submit + await, immediate task ID, progress and outcome |
| `tasks list [--state STATE] [--limit N] [--cursor CURSOR]` | Durable history with deterministic pagination |
| `tasks show TASK_ID` | Current/terminal record and summary |
| `tasks journal TASK_ID [--limit N] [--after-sequence N]` | Ordered durable events |

Every command supports `--json`: stdout contains one final JSON document on
the normal result path; scan progress/task ID and logs use stderr. Plain output
is technical English; Fluent/Telegram UI remains deferred. Exit codes are
`0` read/complete success, `2` invalid request/config, `3` partial scan,
`4` execution/DB/transport failure, `5` executor busy, `130` cancellation.
`interrupted` remains distinct from `cancelled` in history.

Config paths and environment overrides follow the existing base-directory
rules, not arbitrary cwd. History does not load directory/playlist pair files
or construct transports; device commands need directory mappings, not playlist
pairs or Telegram startup. Schema compatibility is checked against the shipped
Alembic head. Migrations are explicit through the existing Alembic workflow:
the application does not call `create_all`, upgrade or downgrade automatically.

Current composition order is frozen config/options, logging, Database/schema
check, registry/provider/manager construction without transport I/O, then (only
for execution) ownership and recovery, command, worker shutdown, ownership
release, Database close and logging close.

### Implementation and acceptance status

The implementation includes application services/DTOs/ports, the SQL journal,
migration `0002`, ownership adapter, bootstrap and CLI. Verification on Windows
includes fake application scenarios, migrated SQLite repositories, migration
round-trip and `alembic check`, real temporary Windows scans, fake Android
partial scans, CLI subprocess JSON/history, executor contention, owner death,
exactly-once recovery, durable cancellation and frozen YAML configuration.
Working databases and Android hardware were not used. Quality checks include
Ruff lint/format, strict mypy and the project test suite. IDE build diagnostics
are limited in this Python project. This is not a production rollout claim.

Operational limitations:

- CLI scan execution rejects in-memory, SQLite `file:` and non-SQLite URLs;
  executor ownership is supported only for ordinary file-backed SQLite paths.
  Application tests can inject an independent ownership policy.
- History skips device/pair construction but still loads the main validated
  config and its runtime overrides. Independence from invalid unrelated config
  or enabled-Telegram secret requirements is not yet established.
- Terminal transitions flush progress on success, failure and cancellation.
  The final record is published only after commit; SQL updates match expected
  state/version. Shutdown drains the progress writer rather than cancelling an
  active SQLite driver call, which otherwise can strand a write transaction.

## Consequences

The first application use case is testable without CLI, Telegram, ORM or
hardware and reuses the existing transports and UoW. History is durable without
turning SQLite into a device configuration store or music catalog ingestion.
Partial Android results stay honest, and read-only work does not weaken path,
coverage or mutation safety contracts.

The slice deliberately excludes metadata/hashing, tracks/playlists ingestion,
matching, synchronization, Omni-Delete, all file mutations, Telegram, daemon/IPC,
automatic retry/resume and multi-process execution. Future work needs separate
design for leases/IPC, retention, persistent full results, musical identity and
atomic mutation journals. The plan records no blocking product decisions.

Rollout uses a temporary/backup database, explicit Alembic upgrade, registry
inspection, a temporary Windows-root scan and journal/restart/cancellation
checks. Android hardware smoke is opt-in, not ordinary CI. Before downgrade,
stop the executor and preserve the database: downgrade to `0001` deletes the
new journal history, not existing track/playlist data. No rollout or final
quality checks are asserted by this documentation update.

## Amendment 2026-11-18 (catalog task kind)

- `TaskKind.CATALOG_SCAN` was added with payload version 2 for its
  context/progress/summary. All `device_scan` v1 payloads remain decodable; a
  task record rejects a payload version that does not match its kind.
- Catalog tasks write monotonic progress counters atomically with track batches
  and do not run the device-scan progress pump. Already committed batches
  survive cancellation and failure.
- `latest_for_device` defaults to `device_scan`, so catalog history never
  replaces the read-only device card history.
- The catalog slice itself (metadata, hashing, temporary files, reconciliation
  and read commands) is specified by [ADR-0027](0027-music-catalog-ingestion-slice.md).
