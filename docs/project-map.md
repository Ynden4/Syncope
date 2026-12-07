# Syncope Project Map

Snapshot of the project structure and executable flows as of 2026-12-05. This
map is based on the source code, CLI, and ADRs 0026–0033. It complements the
README and does not replace the ADRs.

## Architecture

```mermaid
flowchart LR
    CLI["CLI: syncope.main"] --> BOOT["bootstrap.runtime\ncomposition root"]
    BOOT --> CFG["config\nYAML + env"]
    BOOT --> REG["device registry\n+ lazy transport provider"]
    BOOT --> TASKS["application.tasks\nTaskManager / journal flow"]
    TASKS --> USECASES["application use cases\nscan / catalog / playlists / matching / catalog sync / full sync"]
    USECASES --> DOMAIN["domain\nmodels / rules / ports"]
    USECASES --> READERS["infra readers\nmetadata / hashes / M3U8 / flat proof"]
    REG --> DEVICE["infra adapters\nWindows / Android"]
    READERS --> DEVICE
    USECASES --> UOW["Unit of Work protocols"]
    UOW --> DB["db\nSQLAlchemy / repositories / mappers"]
    DB --> SQLITE[("SQLite")]
```

The CLI parses a command, `bootstrap` loads configuration and wires
dependencies, and an application service runs the use case through domain
contracts. Device adapters and the database provide the actual I/O. The domain
does not depend on SQLAlchemy, the CLI, or a concrete transport. Read commands
need neither a transport nor the executor lock. Executing tasks acquire a file
lock next to SQLite, recover unfinished journal records, and run in the
foreground.

## Main Flows

```mermaid
flowchart TD
    A["scan DEVICE"] --> A1["WindowsDevice / AndroidDevice.full_scan"] --> A2["temporary ScanResult + task journal summary"]
    B["catalog scan DEVICE"] --> B1["file snapshot"] --> B2["metadata + hashes"] --> B3["Track / physical location"] --> B4["SQLite batches + task progress"]
    C["playlists scan DEVICE"] --> C1["find .m3u8 files"] --> C2["parse and safely resolve paths"] --> C3["resolve entries to existing tracks"] --> C4["playlist checkpoints + task journal"]
    D["matching run LOCAL REMOTE"] --> D1["read catalog and configured scope"] --> D2["configurable comparison rules"] --> D3["report and task summary"]
    E["catalog sync plan"] --> E1["freeze scope + config fingerprint"] --> E2["read-only observations + flat proof"] --> E3["sealed plan artifact in sync_plans"]
    F["catalog sync apply PLAN_ID"] --> F1["claim plan + pending sync_steps"] --> F2["targeted per-action revalidation"] --> F3["COPY (opt-in DELETE) through step CAS ledger"]
    G["catalog sync inspect PLAN_ID"] --> G1["read ledger"] --> G2["targeted observations for uncertain steps"]
    H["playlists discover"] --> H1["read-only name/content trace"] --> H2["optional save eligible proposals"]
    I["playlists sync plan"] --> I1["resolve playlist pairs + scope"] --> I2["sealed v2/v3 plan"]
    J["playlists sync apply PLAN_ID"] --> J1["preflight + step ledger"] --> J2["guarded publish / replace"] --> J3["verify bytes + CAS-save pair link"]
    K["playlists sync inspect PLAN_ID"] --> K1["read ledger + current bytes"] --> K2["report publish and link state"]
    L["sync run"] --> L1["reserve pair + two-stage plan"] --> L2["sealed catalog/playlist/deletion plan"] --> L3["confirm-deletes gate"] --> L4["orchestrated COPY / playlist / OmniDelete / DB commit"]
```

- **`scan`** observes files and records task state. The file list exists only in
  memory; the durable journal does not store snapshots.
- **`catalog scan`** creates or updates track records, reads tags, and computes
  configured hashes. A physical file is identified by `(device_id, path_key)`;
  rescanning preserves its `TrackId`.
- **`playlists scan`** imports `.m3u8` files; the catalog must be populated
  first. Import does not create tracks from playlist lines or replace the
  previous copy when a file fails or a non-empty playlist has no resolvable
  entries.
- **`matching run`** compares tracks from two devices or a selected directory
  pair using tags, filenames, and available hashes. The report is returned to
  the calling process; the command does not copy or delete files.
- **`catalog sync plan`** freezes one slot, one directory pair, or all configured
  slots, observes both sides read-only, and stores a sealed schema-v1 artifact.
  `--include-deletes` stores schema v2/algorithm 3 with executable DELETE
  previews.
- **`catalog sync apply`** accepts only a stored `plan_id`. It checks the sealed
  artifact, claim ownership, scope and config fingerprint, then revalidates each
  action immediately before dispatch. The durable `sync_steps` CAS ledger is the
  execution truth.
- **`catalog sync inspect`** reads the plan/step ledger and performs read-only
  targeted observations only for uncertain steps.
- **`playlists discover`** traces playlist names and content across two devices
  without writing by default. `--save` persists only eligible proposals.
- **`playlists sync plan`** stores a sealed schema-v2 plan for ordinary playlist
  sync; full-sync playlist subplans use schema v3 with projected COPY guards.
  `playlists.missing_entries: off|report|remove` applies only inside mirrored
  track roots of the selected directory pair and only after exact targeted
  observations; `report` adds a non-blocking issue, `remove` rewrites through the
  guarded path, and `off` keeps the current blocking behavior.
- **`playlists sync apply`** claims a stored plan, rechecks applicability and
  destinations before each step, publishes through platform-specific guarded
  primitives, verifies bytes, then compare-and-swap persists the pair link.
- **`sync run`** is the full-sync entry point: it reserves both devices, builds
  one catalog plus playlist plan and a separate immutable deletion plan, refuses
  deletion targets without `--confirm-deletes`, then executes catalog COPY,
  playlist writes, OmniDelete and the final database transaction through
  `full_sync_runs` / `full_sync_actions`. It is fail-stop and has no resume. It
  applies `full_sync.missing_entries` over the selected slot roots, can complete
  an absent copy of an incomplete pair when `playlists.create_missing` is true
  and persist its CAS link, and treats two proven-absent copies as informational.
  Android create uses a verified hard link or an exclusive `#SYNCOPE-CLAIM`
  marker plus a proven no-copy rename; an interrupted claim blocks the pair as
  `playlist_create_claim_present` until it is inspected and removed.
  With `full_sync.missing_playlists: delete`, a proven-absent master playlist
  plans a guarded follower-file `playlist_delete` (or a verify-absence
  `cleanup_only` retry), then removes catalog playlist rows before the final
  commit and removes/disables the pair configuration with compare-and-swap.

Android library scans are intentionally considered partial: receiving a `DONE`
frame does not prove that directory enumeration was complete. `preserve_tree`
proves absence with targeted `stat` in every selected leader root; `flat` uses
the bounded `find -print0` proof. Any error, timeout, or symlink is an explicit
issue/conflict, never absence.

## Directory Map

| Path | Purpose and current contents |
|---|---|
| `src/syncope/domain/` | Entities, values, rules, and ports for devices and paths, tracks, playlists, snapshots, matching, deletion, and sealed sync models. |
| `src/syncope/application/` | Use cases and DTOs for tasks/recovery, devices, catalog, playlists, matching, catalog sync, full sync, and deletion. |
| `src/syncope/application/catalog_sync/` | Scope resolver, evidence reader, bounded hashing, planner, canonical codec, executor, task-facing executor, and repository ports. |
| `src/syncope/application/full_sync/` | Two-stage planner, deletion planner/executor, strict deletion codec, orchestrator, durable task service, action ledger and ports. |
| `src/syncope/application/playlists/` | Playlist scan/read use cases plus discovery and scoped playlist sync planning, apply, inspect, schema v3 projection and their ports. |
| `src/syncope/application/deletion/` | Direct OmniDelete planning, guarded playlist/audio steps, codec, service, and repository ports. |
| `src/syncope/infra/` | Port implementations: safe Windows filesystem access, Android ADB, metadata/hashing, temporary workspaces, and process ownership locks. |
| `src/syncope/db/` | SQLAlchemy models, mappers, repositories, Unit of Work, and Alembic migrations for catalog, playlists, task journal, catalog sync, playlist sync, deletion, and full-sync run/action ledgers (head: `0013_full_sync_playlist_delete`). |
| `src/syncope/config/` | Pydantic schemas, YAML loading and atomic writing, pair configurations, environment secrets, and runtime settings conversion. |
| `src/syncope/bootstrap/` | Composition root for configuration, registry, transports, services, database, sync executor, full-sync planner/service, and startup/shutdown order. |
| `src/syncope/ui/cli/` | CLI/JSON rendering and commands. Entry points live in `src/syncope/main.py`; `src/syncope/__main__.py` supports `python -m syncope`. |
| `src/syncope/ui/telegram/`, `src/syncope/plugins/` | Structural placeholders for a future UI and extensions; there is no working Telegram bot or plugin use case yet. |
| `src/syncope/core/`, `src/syncope/logging/` | Reserved packages for events/i18n, plus logging infrastructure with secret redaction and diagnostics. |
| `scripts/` | Maintenance helpers; currently ADB connection setup and status commands. |
| `pyproject.toml`, `uv.lock`, `alembic.ini` | Python build and dependencies, code-quality settings, and SQLite migration configuration. |
| `config/*.example.yaml`, `.env.example` | Versioned configuration templates. Working configuration files and `.env` are gitignored. |
| `data/` | Local SQLite database, executor lock file, cache, and temporary workspace; runtime data, not source code. |
| `tests/unit/`, `tests/integration/`, `tests/e2e/` | Unit coverage for domain/services, integration coverage for adapters/database/configuration/sync/full-sync apply, and CLI subprocess checks. `tests/integration/adb` includes opt-in hardware tests. |
| `docs/adr/` | Canonical architectural decision records in English. Index: `docs/adr/README.md`. |

## Available CLI Commands

Entry point: `uv run python -m syncope.main` (also `uv run python -m syncope`).
Apply the database schema first: `uv run alembic upgrade head`.

| Command | Purpose |
|---|---|
| `devices list` / `devices show ID` | Configured devices and their latest scan history, without connecting. |
| `scan ID` | Foreground read-only device scan. |
| `catalog scan ID`, `catalog list`, `catalog show ID`, `catalog search TEXT` | Import audio tracks and query the catalog. |
| `catalog sync plan --left-device ID --right-device ID [--slot SLOT \| --pair PAIR] [--include-deletes]` | Build and persist a sealed catalog sync plan. |
| `catalog sync apply PLAN_ID [--confirm-deletes]` / `catalog sync inspect PLAN_ID [--observe]` | Apply or inspect a stored catalog plan and its step ledger. |
| `playlists scan ID`, `playlists list`, `playlists show ID` | Import M3U8 files and query playlists. |
| `playlists discover --left-device ID --right-device ID [--save]` | Trace playlist matches; optionally save eligible proposals. |
| `playlists sync plan --left-device ID --right-device ID [--pair PAIR_ID]` | Build and persist a sealed playlist sync plan. |
| `playlists sync apply PLAN_ID` / `playlists sync inspect PLAN_ID` | Apply a stored playlist plan or inspect its ledger and publish/link state. |
| `matching run --local-device ID --remote-device ID [--pair PAIR_ID]` | Match catalog tracks across two sides. |
| `sync run --left-device ID --right-device ID [--slot SLOT \| --pair PAIR] [--playlist-pair ID] [--scope-policy device\|catalog_scope] [--confirm-deletes]` | Plan, confirm and execute one full sync. |
| `catalog omni-delete ID`, `catalog delete-device ID`, `catalog delete-db ID`; `playlists delete-device ID`, `playlists delete-db ID` | Explicit deletion paths. |
| `deletion inspect PLAN_ID [--observe]`, `deletion apply PLAN_ID --confirm`, `deletion resume PLAN_ID --confirm` | Direct OmniDelete plan inspection/apply/resume. |
| `tasks list`, `tasks show ID`, `tasks journal ID` | Read task history and ordered journal events. |

Executing commands support `--json`; pass the global `--config PATH` before the
subcommand. Set up Android connections with `scripts/adb_setup.py`. File
operations use `async_adbutils`, not the `adb` CLI.

## Implemented and Deferred

**Working vertical slices:** domain safety and identity contracts; Windows and
Android adapters; configuration and SQLite; durable task journal and foreground
CLI; read-only scans; catalog ingestion; M3U8 import and reads; matching with
configurable rules; playlist-pair discovery; scoped playlist sync with guarded
creation/replacement and persisted links; sealed catalog sync plan/apply/inspect
with a step ledger and bounded flat proof; explicit OmniDelete, device-only and
DB-only deletion; and the composed Full sync with `full_sync.scope_policy`,
`full_sync.missing_entries`, `full_sync.missing_playlists`, create-missing
completion, playlist suppression/projected guards, `playlist_delete` cleanup, one
durable run ledger and no resume.

**Deferred or placeholders:** change reconciliation beyond the sealed
create/delete modes, a Telegram UI, source/downloader plugins, and reports.

## Further Reading

- `README.md` — installation, configuration, and quick start.
- `docs/adr/0026-application-tasks-device-slice.md` — tasks, journal, and CLI lifecycle.
- `docs/adr/0027-music-catalog-ingestion-slice.md` and `0028-catalog-tag-modes-android-partial-reads.md` — catalog ingestion.
- `docs/adr/0029-playlist-ingestion-slice.md` — playlist import.
- `docs/adr/0030-sync-create-only.md` — frozen scope, sealed plans, create-only apply, partial revalidation.
- `docs/adr/0031-playlist-sync.md` — playlist discovery and scoped sync plans, guarded publication, step ledger.
- `docs/adr/0032-explicit-deletion.md` — OmniDelete and explicit deletion paths.
- `docs/adr/0033-full-sync.md` — full-sync composition, run ledger and fail-stop policy.
- `docs/adr/0034-playlist-missing-cleanup.md` — missing-entry modes, create-missing completion and master playlist deletion.
- `docs/adr/0035-playlist-exclusive-claim-create.md` — portable Android create via exclusive claim and no-copy rename.
- `docs/базовая концепция.txt` — original specification. Keep this file unchanged; record updates in ADRs.
