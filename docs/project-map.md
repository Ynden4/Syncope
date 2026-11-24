# Syncope Project Map

Snapshot of the project structure and executable flows as of 2026-11-24. This map is based on the source code, CLI, and ADRs 0026–0029. It complements the README and does not replace the ADRs.

## Architecture

```mermaid
flowchart LR
    CLI["CLI: syncope.main"] --> BOOT["bootstrap.runtime\ncomposition root"]
    BOOT --> CFG["config\nYAML + env"]
    BOOT --> REG["device registry\n+ lazy transport provider"]
    BOOT --> TASKS["application.tasks\nTaskManager / journal flow"]
    TASKS --> USECASES["application use cases\nscan / catalog / playlists / matching"]
    USECASES --> DOMAIN["domain\nmodels / rules / ports"]
    USECASES --> READERS["infra readers\nmetadata / hashes / M3U8"]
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
```

- **`scan`** observes files and records task state. The file list exists only in memory; the durable journal does not store snapshots.
- **`catalog scan`** creates or updates track records, reads tags, and computes configured hashes. A physical file is identified by `(device_id, path_key)`; rescanning it preserves its `TrackId`.
- **`playlists scan`** imports `.m3u8` files; the catalog must be populated first. Import does not create tracks from playlist lines or replace the previous copy when a file fails or a non-empty playlist has no resolvable entries.
- **`matching run`** compares tracks from two devices or a selected directory pair using tags, filenames, and available hashes. The report is returned to the calling process; the command does not copy or delete files.

Android library scans are intentionally considered partial: receiving a `DONE` frame does not prove that directory enumeration was complete. An Android file's absence therefore does not prove deletion or trigger destructive reconciliation.

## Directory Map

| Path | Purpose and current contents |
|---|---|
| `src/syncope/domain/` | Entities, values, rules, and ports for devices and paths, tracks, playlists, snapshots, matching, and sync/deletion models. |
| `src/syncope/application/` | Use cases and DTOs for tasks/recovery, devices, catalog, playlists, and matching. `sync/`, `deletion/`, `reports/`, and `settings/` do not yet contain full use cases. |
| `src/syncope/infra/` | Port implementations: safe Windows filesystem access, Android ADB, metadata/mutagen, hashing, temporary workspaces, and process ownership locks. |
| `src/syncope/db/` | SQLAlchemy models, mappers, repositories, Unit of Work, and Alembic migrations for the catalog, playlists, and task journal. |
| `src/syncope/config/` | Pydantic schemas, YAML loading and atomic writing, pair configurations, environment secrets, and runtime settings conversion. |
| `src/syncope/bootstrap/` | Composition root for configuration, device registry, lazy transports, services, database, and startup/shutdown order. |
| `src/syncope/ui/cli/` | CLI/JSON rendering. Commands and argument parsing live in `src/syncope/main.py`; `src/syncope/__main__.py` supports `python -m syncope`. |
| `src/syncope/ui/telegram/`, `src/syncope/plugins/` | Structural placeholders for a future UI and extensions; there is no working Telegram bot or plugin use case yet. |
| `src/syncope/core/`, `src/syncope/logging/` | Reserved packages for events/i18n, plus logging infrastructure with secret redaction and diagnostics. |
| `scripts/` | Maintenance helpers; currently includes explicit ADB connection setup and status commands. |
| `pyproject.toml`, `uv.lock`, `alembic.ini` | Python build and dependencies, code-quality settings, and SQLite migration configuration. |
| `config/*.example.yaml`, `.env.example` | Versioned configuration templates. Working configuration files and `.env` are gitignored. |
| `data/` | Local SQLite database and executor lock file; these are runtime data, not source code. |
| `tests/unit/`, `tests/integration/`, `tests/e2e/` | Unit coverage for domain/services, integration coverage for adapters/database/configuration, and CLI subprocess checks. `tests/integration/adb` also includes opt-in hardware tests. |
| `docs/adr/` | Canonical architectural decision records in English. Index: `docs/adr/README.md`. |
| `ai-context/` | Local, gitignored handoff notes; `project-state.md` predates the current ADR-0027–0029 slices. |

## Available CLI Commands

Entry point: `uv run python -m syncope.main` (also `uv run python -m syncope`). Apply the database schema first: `uv run alembic upgrade head`.

| Command | Purpose |
|---|---|
| `devices list` / `devices show ID` | Configured devices and their latest scan history, without connecting to them. |
| `scan ID` | Foreground read-only device scan. |
| `catalog scan ID`, `catalog list`, `catalog show ID`, `catalog search TEXT` | Import audio tracks and query the catalog. |
| `playlists scan ID`, `playlists list`, `playlists show ID` | Import M3U8 files and query playlists. |
| `matching run --local-device ID --remote-device ID [--pair PAIR_ID]` | Match catalog tracks across two sides. |
| `tasks list`, `tasks show ID`, `tasks journal ID` | Read task history and ordered journal events. |

Executing commands support `--json`; pass the global `--config PATH` before the subcommand. Set up Android connections with `scripts/adb_setup.py`. File operations use `async_adbutils`, not the `adb` CLI.

## Implemented and Deferred

**Working vertical slices:** domain safety and identity contracts; Windows and Android adapters; configuration and SQLite; durable task journal and foreground CLI; read-only scans; catalog ingestion; M3U8 import and reads; matching with configurable rules.

**Contracts or placeholders only:** applying sync plans, change reconciliation, Omni-Delete, a full Telegram UI, source/downloader plugins, and reports. The presence of domain types, dependencies, or ADRs does not mean the corresponding use case is wired into the application.

## Further Reading

- `README.md` — installation, configuration, and quick start.
- `docs/adr/0026-application-tasks-device-slice.md` — tasks, journal, and CLI lifecycle.
- `docs/adr/0027-music-catalog-ingestion-slice.md` and `0028-catalog-tag-modes-android-partial-reads.md` — catalog ingestion.
- `docs/adr/0029-playlist-ingestion-slice.md` — playlist import.
- `docs/базовая концепция.txt` — original specification. Keep this file unchanged; record updates in ADRs.
