# Syncope Project Map

Snapshot of the project structure and executable flows as of 2026-12-01. This map is based on the source code, CLI, and ADRs 0026–0031. It complements the README and does not replace the ADRs.

## Architecture

```mermaid
flowchart LR
    CLI["CLI: syncope.main"] --> BOOT["bootstrap.runtime\ncomposition root"]
    BOOT --> CFG["config\nYAML + env"]
    BOOT --> REG["device registry\n+ lazy transport provider"]
    BOOT --> TASKS["application.tasks\nTaskManager / journal flow"]
    TASKS --> USECASES["application use cases\nscan / catalog / playlists / matching / sync"]
    USECASES --> DOMAIN["domain\nmodels / rules / ports"]
    USECASES --> READERS["infra readers\nmetadata / hashes / M3U8 / flat proof"]
    REG --> DEVICE["infra adapters\nWindows / Android"]
    READERS --> DEVICE
    USECASES --> UOW["Unit of Work protocols"]
    UOW --> DB["db\nSQLAlchemy / repositories / mappers"]
    DB --> SQLITE[("SQLite")]
```

The CLI parses a command, `bootstrap` loads configuration and wires dependencies, and an application service runs the use case through domain contracts. Device adapters and the database provide the actual I/O. The domain does not depend on SQLAlchemy, the CLI, or a concrete transport. Read commands need neither a transport nor the executor lock. Executing tasks acquire a file lock next to SQLite, recover unfinished journal records, and run in the foreground.

## Main Flows

```mermaid
flowchart TD
    A["scan DEVICE"] --> A1["WindowsDevice / AndroidDevice.full_scan"] --> A2["temporary ScanResult + task journal summary"]
    B["catalog scan DEVICE"] --> B1["file snapshot"] --> B2["metadata + hashes"] --> B3["Track / physical location"] --> B4["SQLite batches + task progress"]
    C["playlists scan DEVICE"] --> C1["find .m3u8 files"] --> C2["parse and safely resolve paths"] --> C3["resolve entries to existing tracks"] --> C4["playlist checkpoints + task journal"]
    D["matching run LOCAL REMOTE"] --> D1["read catalog and configured scope"] --> D2["configurable comparison rules"] --> D3["report and task summary"]
    E["sync plan"] --> E1["freeze scope + config fingerprint"] --> E2["read-only observations + flat proof"] --> E3["sealed plan artifact in sync_plans"]
    F["sync apply PLAN_ID"] --> F1["claim plan + pending sync_steps"] --> F2["targeted per-action revalidation"] --> F3["create-only COPY through step CAS ledger"]
    G["sync inspect PLAN_ID"] --> G1["read ledger"] --> G2["targeted observations for uncertain steps"]
    H["playlists discover"] --> H1["read-only name/content trace"] --> H2["optional save eligible proposals"]
    I["playlists sync plan"] --> I1["resolve playlist pairs + scope"] --> I2["sealed v2 plan"]
    J["playlists sync apply PLAN_ID"] --> J1["preflight + step ledger"] --> J2["guarded publish / replace"] --> J3["verify bytes + CAS-save pair link"]
    K["playlists sync inspect PLAN_ID"] --> K1["read ledger + current bytes"] --> K2["report publish and link state"]
```

- **`scan`** observes files and records task state. The file list exists only in memory; the durable journal does not store snapshots.
- **`catalog scan`** creates or updates track records, reads tags, and computes configured hashes. A physical file is identified by `(device_id, path_key)`; rescanning it preserves its `TrackId`.
- **`playlists scan`** imports `.m3u8` files; the catalog must be populated first. Import does not create tracks from playlist lines or replace the previous copy when a file fails or a non-empty playlist has no resolvable entries.
- **`matching run`** compares tracks from two devices or a selected directory pair using tags, filenames, and available hashes. The report is returned to the calling process; the command does not copy or delete files.
- **`sync plan`** freezes one slot, one directory pair, or all configured slots, observes both sides read-only, and stores a sealed schema-v1 artifact. `--pair` selects exactly the two physical roots of that pair, not every mirror of the slot.
- **`sync apply`** accepts only a stored `plan_id`. It checks the sealed artifact, claim ownership, scope and config fingerprint, then revalidates each COPY target/source immediately before dispatch. A full dry-plan replay is deliberately avoided; the durable `sync_steps` CAS ledger is the execution truth.
- **`sync inspect`** reads the plan/step ledger and performs read-only targeted observations only for uncertain steps; it never changes state, claim, or task history.
- **`playlists discover`** traces playlist names and content across two devices without writing by default. `--save` persists only eligible proposals; unverified name matches require explicit acceptance.
- **`playlists sync plan`** stores a sealed schema-v2 plan for selected playlist pairs. It supports guarded creation of missing copies when enabled and does not touch either device.
- **`playlists sync apply`** claims a stored plan, rechecks applicability and destinations before each step, publishes through platform-specific guarded primitives, verifies bytes, then compare-and-swap persists the pair link. Uncertain publishes are not retried automatically.
- **`playlists sync inspect`** reads the plan/step ledger and current playlist bytes, reporting publish and link state without publishing or changing pair configuration.

Android library scans are intentionally considered partial: receiving a `DONE` frame does not prove that directory enumeration was complete. `preserve_tree` proves absence with targeted `stat` in every selected leader root; `flat` uses the bounded `find -print0` proof. Any error, timeout, or symlink is an explicit issue/conflict, never absence.

## Directory Map

| Path | Purpose and current contents |
|---|---|
| `src/syncope/domain/` | Entities, values, rules, and ports for devices and paths, tracks, playlists, snapshots, matching, and sealed sync models. |
| `src/syncope/application/` | Use cases and DTOs for tasks/recovery, devices, catalog, playlists, matching, and sync planning/apply/inspect. |
| `src/syncope/application/sync/` | Scope resolver, evidence reader, bounded hashing, planner, canonical codec, create-only executor, task-facing executor and repository ports. |
| `src/syncope/application/playlists/` | Playlist scan/read use cases plus discovery and scoped playlist sync planning, apply, inspect, and their ports. |
| `src/syncope/infra/` | Port implementations: safe Windows filesystem access, Android ADB (including bounded flat proof, hard links, and guarded playlist publishing), metadata/mutagen, hashing, temporary workspaces, and process ownership locks. |
| `src/syncope/db/` | SQLAlchemy models, mappers, repositories, Unit of Work, and Alembic migrations for the catalog, playlists, task journal, sealed sync plans, and sync step ledgers (head: `0009_playlist_sync`). |
| `src/syncope/config/` | Pydantic schemas, YAML loading and atomic writing, pair configurations, environment secrets, and runtime settings conversion. |
| `src/syncope/bootstrap/` | Composition root for configuration, device registry, lazy transports, services, database, sync executor, and startup/shutdown order. |
| `src/syncope/ui/cli/` | CLI/JSON rendering. Commands and argument parsing live in `src/syncope/main.py`; `src/syncope/__main__.py` supports `python -m syncope`. |
| `src/syncope/ui/telegram/`, `src/syncope/plugins/` | Structural placeholders for a future UI and extensions; there is no working Telegram bot or plugin use case yet. |
| `src/syncope/core/`, `src/syncope/logging/` | Reserved packages for events/i18n, plus logging infrastructure with secret redaction and diagnostics. |
| `scripts/` | Maintenance helpers; currently includes explicit ADB connection setup and status commands. |
| `pyproject.toml`, `uv.lock`, `alembic.ini` | Python build and dependencies, code-quality settings, and SQLite migration configuration. |
| `config/*.example.yaml`, `.env.example` | Versioned configuration templates. Working configuration files and `.env` are gitignored. |
| `data/` | Local SQLite database, executor lock file, cache, and temporary workspace; these are runtime data, not source code. |
| `tests/unit/`, `tests/integration/`, `tests/e2e/` | Unit coverage for domain/services, integration coverage for adapters/database/configuration/sync apply, and CLI subprocess checks. `tests/integration/adb` also includes opt-in hardware tests. |
| `docs/adr/` | Canonical architectural decision records in English. Index: `docs/adr/README.md`. |
| `ai-context/` | Local, gitignored handoff notes for future agents. |

## Available CLI Commands

Entry point: `uv run python -m syncope.main` (also `uv run python -m syncope`). Apply the database schema first: `uv run alembic upgrade head`.

| Command | Purpose |
|---|---|
| `devices list` / `devices show ID` | Configured devices and their latest scan history, without connecting to them. |
| `scan ID` | Foreground read-only device scan. |
| `catalog scan ID`, `catalog list`, `catalog show ID`, `catalog search TEXT` | Import audio tracks and query the catalog. |
| `playlists scan ID`, `playlists list`, `playlists show ID` | Import M3U8 files and query playlists. |
| `playlists discover --left-device ID --right-device ID [--save]` | Trace playlist matches; optionally save eligible proposals. |
| `playlists sync plan --left-device ID --right-device ID [--pair PAIR_ID]` | Build and persist a sealed playlist sync plan. |
| `playlists sync apply PLAN_ID` / `playlists sync inspect PLAN_ID` | Apply a stored playlist plan or inspect its ledger and publish/link state. |
| `matching run --local-device ID --remote-device ID [--pair PAIR_ID]` | Match catalog tracks across two sides. |
| `sync plan --left-device ID --right-device ID [--slot SLOT \| --pair PAIR]` | Build and persist a sealed dry plan. |
| `sync apply PLAN_ID` / `sync apply --plan-id PLAN_ID` | Apply the create-only COPY actions of a claimed plan. |
| `sync inspect PLAN_ID` / `sync inspect --plan-id PLAN_ID` | Read the stored plan and step ledger; observe uncertain steps read-only. |
| `tasks list`, `tasks show ID`, `tasks journal ID` | Read task history and ordered journal events. |

Executing commands support `--json`; pass the global `--config PATH` before the subcommand. Set up Android connections with `scripts/adb_setup.py`. File operations use `async_adbutils`, not the `adb` CLI. `sync plan --json` prints `{task_id, plan, apply_available}`; `sync apply --json` prints one terminal document; `sync inspect --json` prints `{plan_id, observations}`.

## Implemented and Deferred

**Working vertical slices:** domain safety and identity contracts; Windows and Android adapters; configuration and SQLite; durable task journal and foreground CLI; read-only scans; catalog ingestion; M3U8 import and reads; matching with configurable rules; playlist-pair discovery; scoped playlist sync with guarded creation/replacement and persisted links; sealed library sync plan/apply/inspect with a create-only step ledger, bounded flat proof, and local conflict isolation.

**Contracts or placeholders only:** physical DELETE and full deletion proofs, change reconciliation, Omni-Delete, a full Telegram UI, source/downloader plugins, and reports. `delete_previews` are report-only and are never executed. The presence of domain types, dependencies, or ADRs does not mean the corresponding use case is wired into the application.

## Further Reading

- `README.md` — installation, configuration, and quick start.
- `docs/adr/0026-application-tasks-device-slice.md` — tasks, journal, and CLI lifecycle.
- `docs/adr/0027-music-catalog-ingestion-slice.md` and `0028-catalog-tag-modes-android-partial-reads.md` — catalog ingestion.
- `docs/adr/0029-playlist-ingestion-slice.md` — playlist import.
- `docs/adr/0030-sync-create-only.md` — frozen scope, sealed plans, create-only apply, partial revalidation, and deferred delete proofs.
- `docs/adr/0031-playlist-sync.md` — playlist discovery and scoped sync plans, guarded publication, step ledger, and pair-link persistence.
- `docs/базовая концепция.txt` — original specification. Keep this file unchanged; record updates in ADRs.
