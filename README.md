# Syncope

[English](README.md) | [Русский](README.ru.md)

Local async service for cataloging, intelligent deduplication and cross-platform synchronization of a music library between a Windows PC and an Android device (via ADB), with playlist management.

> **Status:** MVP (CLI). Implemented: the domain layer, architecture documentation, tooling, the Windows filesystem and Android ADB transports, persistence and configuration, read-only device scans, music catalog ingestion, playlist ingestion, matching, playlist pair discovery, scoped playlist sync with guarded creation and link persistence, the durable task journal, sealed synchronization planning/apply (COPY by default, opt-in DELETE) with an inspectable step ledger, explicit deletion (OmniDelete, device-only and DB-only removal), opt-in versioned sync DELETE actions, and the composed full sync (`sync run`) over catalog COPY, playlist writes and proven OmniDelete targets with one durable run ledger. The Telegram UI and download plugins are not implemented yet.
>
> **Android completeness:** library scans are deliberately conservative. A sync `DONE` frame does not prove a successful `opendir`/`readdir`, so Android LIBRARY snapshots stay partial and cannot justify automatic destructive reconciliation. For `preserve_tree`, absence is checked by a targeted `stat` of every selected root; for `flat`, a bounded recursive proof with `find -print0`, `stat_v2` and directory identity is used. Any error, timeout or symlink yields an explicit issue/conflict instead of absence.

## Key ideas

- **Hyper-configurability** — behavior of every system node (matching strategies, download pools, master device, file layout) is defined by a granular `config/config.yaml`, editable both by hand and via the bot at runtime.
- **Headless core with a Telegram UI** — the Sync/Catalog Engine runs autonomously; the Telegram bot (`aiogram 3.x` + `aiogram-dialog`) is an external control panel and state visualizer.
- **DDD & Data Mapper** — `domain` / `application` / `infra` / `db` layers with `Base*` contracts; ORM models are isolated from domain entities.
- **Async-first** — fully non-blocking I/O: disk, network, ADB (`async_adbutils`) and CLI subprocesses.

## Tech stack

Python 3.12+ · SQLite (aiosqlite) · SQLAlchemy 2.1.4 · Alembic · ruamel.yaml + pydantic · mutagen · aiohttp · jmespath · async_adbutils · aiogram 3.x + aiogram-dialog · matplotlib · openpyxl · Fluent (i18n)

Development: uv · ruff · mypy (strict) · pytest

## Project layout

```
src/syncope/
├── application/   # use cases: catalog, matching, sync, deletion, tasks, ...
├── bootstrap/     # composition root, application lifecycle
├── config/        # YAML Engine: config.yaml loader / writer / validators
├── core/          # events, i18n port
├── db/            # SQLAlchemy models, mappers, repositories, migrations
├── domain/        # entities, value objects, rules and ports
├── infra/         # adapters: adb, fs, hashing, metadata, http, cache, proc
├── plugins/       # extension modules: ytdlp, vk_music, shazamio, tag_organizer
├── ui/cli/        # foreground CLI: devices, scans, catalog, playlists, tasks
└── ui/telegram/   # bot: dialogs, keyboards, middlewares, presenters, locales
tests/             # unit / integration / e2e + factories & fixtures
docs/adr/          # architectural decision records (EN)
```

## Installation

Install the locked dependencies, bootstrap the working files from the shipped examples, apply the schema once and verify the console entry point:

```bash
uv sync --locked
cp config/config.example.yaml config/config.yaml
cp config/directory_pairs.example.yaml config/directory_pairs.yaml
cp config/playlist_pairs.example.yaml config/playlist_pairs.yaml
cp .env.example .env
uv run alembic upgrade head
uv run syncope devices list
```

`uv run syncope ...` is equivalent to `uv run python -m syncope.main ...`.

## Configuration

`config/config.yaml` is the single source of truth for general settings. It is validated by strict pydantic schemas and can be edited both by hand and by the bot; programmatic changes atomically replace only the affected branch and preserve comments outside it. `devices.items` is a list of descriptors discriminated by `kind`, so any number of Windows and Android devices is supported; `devices.master` is a device id or `bidirectional`. Two **pair files** are kept separately because they are machine-specific or auto-generated, while `full_sync.scope_policy` and `deletion` stay in `config.yaml` and are listed below:

- `config/directory_pairs.yaml` — library roots mapped between devices by device id (`targets`, `playlist_targets`, `paths`, `roles`, `excluded`). This file is maintained manually. `roles` (`tracks`/`playlists`) apply to the deepest matching root; omitted roles mean both. `targets` must name an existing tracks-role root, `playlist_targets` a playlists-role root; both are optional for a playlist-only device. Device `excluded` folders apply regardless of role.
- `config/playlist_pairs.yaml` — playlist pairs with an optional `master` device and one or more refs. It is populated by `playlists discover --save` or by a confirmed `playlists sync apply`; new auto pairs start with `master: null`, manual edits (`source: manual`) are preserved, and created pairs use `matched_by: created` with `confidence: null`. A pair may start with only one ref; `playlists.create_missing: true` creates the missing copy and compare-and-swap adds the second ref after a verified publish.
- `playlists.missing_entries` (`off` by default, `report` or `remove`) handles lines whose file exists on neither paired device. Cleanup is allowed only inside a directory pair whose `tracks` roots mirror each other and only after exact targeted observations; `report` records a non-blocking issue without rewriting, `remove` rewrites the playlist without the line, and an empty playlist stays valid (`#EXTM3U`). `full_sync.missing_entries` overrides it for `sync run`, and the effective mode is sealed into the plan.
- `full_sync.scope_policy` (`device` by default, or `catalog_scope`) controls how far a full-sync deletion decision looks at known copies. `device` keeps a row with a known copy outside the selected pair; `catalog_scope` skips the whole candidate when any known location is outside the selected catalog scope. The value is sealed into the plan.
- `full_sync.missing_playlists` (`keep` by default, `report` or `delete`) handles a master playlist file proven absent. `report` keeps everything and records information; `delete` removes the exact follower copy (or only verifies its absence with `cleanup_only` when both sides are absent), removes the catalog playlist rows, and removes or disables the pair configuration with compare-and-swap. Bidirectional pairs are never deleted, and `--confirm-deletes` is required.
- `deletion` in `config.yaml` controls OmniDelete only: `omni.matched_copies` (`off`, `accepted`, or the default `sha256`), an optional `omni.matching_min_score`, `playlists.purge` (default `true`), and `playlists.unsupported` (`block` or `preserve`). `playlists.auto_purge_on_delete` remains a deprecated alias for `deletion.playlists.purge`. Direct device/DB deletion does not depend on this policy.
- `logging` controls only the `syncope` logger namespace: `level`, rotating `file` (`null` disables file output), `max_bytes`, `backup_count`, and `console` (stderr). Explicitly supplied secrets are redacted; tokens and ADB pairing codes must never be logged.

Bootstrap the working files from the shipped examples as shown in [Installation](#installation). The working files are gitignored; only the examples are committed. Secrets (the Telegram token and future plugin tokens) belong in `.env`, never in YAML. Relative paths are resolved from the project root, not from the process working directory. Non-standard locations can be selected with `SYNCOPE_CONFIG`, `SYNCOPE_DIRECTORY_PAIRS` and `SYNCOPE_PLAYLIST_PAIRS`; `SYNCOPE_DATABASE_URL` and `SYNCOPE_ANDROID_SERIAL` override the database URL and the serial of the single enabled Android device at runtime without changing the file.

## Foreground CLI

The implemented slice is a headless foreground CLI. The schema is applied once, as shown in Installation; run the commands from the project root:

```bash
uv run python -m syncope.main devices list
uv run python -m syncope.main devices show pc
uv run python -m syncope.main scan pc
uv run python -m syncope.main catalog scan pc
uv run python -m syncope.main catalog list --limit 50
uv run python -m syncope.main catalog show <track id>
uv run python -m syncope.main catalog search <text>
uv run python -m syncope.main playlists scan pc
uv run python -m syncope.main playlists list --limit 50
uv run python -m syncope.main playlists discover --left-device pc --right-device phone --json
uv run python -m syncope.main playlists sync plan --left-device pc --right-device phone --json
uv run python -m syncope.main playlists sync apply <32 hex> --json
uv run python -m syncope.main playlists sync inspect <32 hex> --json
uv run python -m syncope.main playlists sync inspect <32 hex> --backup-dir <dir>
uv run python -m syncope.main matching run --local-device pc --remote-device phone
uv run python -m syncope.main matching run --local-device pc --remote-device phone --pair <pair id>
uv run python -m syncope.main catalog sync plan --left-device pc --right-device phone --slot music
uv run python -m syncope.main catalog sync plan --left-device pc --right-device phone --slot music --include-deletes
uv run python -m syncope.main catalog sync apply --plan-id <32 hex> --json
uv run python -m syncope.main catalog sync apply --plan-id <32 hex> --confirm-deletes --json
uv run python -m syncope.main catalog sync inspect --plan-id <32 hex> --json
uv run python -m syncope.main catalog sync inspect --plan-id <32 hex> --observe --json
uv run python -m syncope.main sync run --left-device pc --right-device phone --slot music
uv run python -m syncope.main sync run --left-device pc --right-device phone --slot music --confirm-deletes --json
uv run python -m syncope.main sync run --left-device pc --right-device phone --pair <pair id> --playlist-pair <pair id> --scope-policy device
uv run python -m syncope.main catalog omni-delete <track id> --json
uv run python -m syncope.main catalog delete-device <track id> --device pc --json
uv run python -m syncope.main catalog delete-db <track id> --confirm --json
uv run python -m syncope.main playlists delete-device <playlist id> --json
uv run python -m syncope.main playlists delete-db <playlist id> --confirm --json
uv run python -m syncope.main deletion inspect <plan id> --json
uv run python -m syncope.main deletion inspect <plan id> --observe --json
uv run python -m syncope.main deletion apply <plan id> --confirm --json
uv run python -m syncope.main deletion resume <plan id> --confirm --json
uv run python -m syncope.main tasks list
uv run python -m syncope.main tasks show <task id> --json
uv run python -m syncope.main tasks journal <task id> --json
```

Synchronization is fail-stop. By default `catalog sync plan` stores a sealed schema-v1 plan and `catalog sync apply` performs COPY actions through the durable `sync_steps` ledger; delete previews are report-only and never executed. With `--include-deletes`, the plan is sealed as schema-v2/algorithm-3 and only fresh, proven DELETE previews become executable actions; `catalog sync apply` then requires `--confirm-deletes`. `catalog sync inspect` reads the stored plan and step ledger without devices or transports, and `--observe` records read-only observations of uncertain steps.

`scan DEVICE` takes the read-only device snapshot. `catalog scan DEVICE` parses metadata, hashes eligible audio and stores tracks; audio outside `tracks`-role roots is skipped before I/O. `playlists scan DEVICE` imports `.m3u8` files only from `playlists`-role roots and resolves entries only against tracks already in the catalog: run `catalog scan` first; missing tracks are reported as diagnostics and are never created by playlist import. A nested playlist-only root is never treated as a music root, and an entry may point from a playlist root into a tracks root but not the reverse. Android playlist entries written with `/sdcard`, `/storage/self/primary` or `/mnt/sdcard` are normalized to the storage path used by the configured roots before matching. Read commands do not acquire a transport or the executor lock. Add `--json` for UTF-8 JSON output. Exit codes: `0` success, `2` invalid input/unknown id/missing confirmation/unknown or already-started plan, `3` partial scan, conflict, unproven proof, incomplete or uncertain apply, `4` transport/database/journal failure, `5` executor busy, `130` cancelled.

### Playlist sync

`playlists discover` performs a read-only name/content trace and prints proposals (including ambiguous and unverified ones). `--save` appends only eligible auto pairs with `master: null`; `--accept-unverified` explicitly confirms unverified name matches. Existing manual, master, disabled and created rows reserve their physical sides; nothing is written without `--save`.

`playlists sync plan` stores a sealed v2 plan without touching either device. `--pair` restricts the plan to one pair id. With `playlists.create_missing: true`, the planner may create a missing copy from the sole valid source copy of an enabled pair, or synthesize a pair for a genuinely unpaired playlist when the live listing matches the catalog and discovery has no proposal for it. An explicit ref wins over mapping; otherwise the missing path follows the same directory pair id with the `playlists` role, then `playlist_targets`, preserving subfolders and the source basename. In `master` mode the source must be the leader; in `bidirectional` either absent side may be created. Empty sources render a valid `#EXTM3U`; unresolved entries block the whole create. Pairs that are missing both sides, unknown/occupied destinations, collisions and ambiguous discovery get an issue and no action. With `playlists.missing_entries: report|remove`, lines proven absent on every mirrored side are reported without a rewrite or removed through the normal guarded merge; unrelated lines and lines whose file exists on any side are untouched. `sync run` may additionally create an absent copy of a selected incomplete pair when `create_missing` is enabled, and two proven-absent sides remain informational instead of blocking. Android creation prefers a verified hard link and otherwise uses an exclusive `#SYNCOPE-CLAIM` marker followed by a proven no-copy rename, so hard-linkless FUSE storage no longer disables create; an interrupted claim is reported as `playlist_create_claim_present` and must be inspected and removed before a new plan.

`playlists sync apply` accepts only a stored `plan_id`. It re-reads the pair store and config fingerprint, preflights applicability before starting each ledger step, rechecks the target before dispatch, verifies the published bytes and only then persists the pair link with compare-and-swap. Only replacement steps carry a backup; create steps have `backup = NULL`. Windows uses a guarded parent chain plus `rename_without_replacing`; Android uses a verified same-directory hard-link publication, never `mv -n`, a direct `push` or a partially visible copy. A missing safe primitive yields `create_unavailable`. If dispatch cannot be proven or the YAML link cannot be saved, the apply stops with `uncertain` (`create_uncertain` / `playlist_link_unsaved`) and never retries the publish. `playlists sync inspect` reads the ledger and current bytes without devices (optionally exporting stored replace backups), reports `published`/`absent`/`divergent`/`unknown`, `link_state` (`saved`/`missing`/`not_required`) and backup availability.

### Catalog sync

`catalog sync plan` creates a durable `catalog_sync_plan` task, observes both sides and stores a sealed JSON plan in `sync_plans`; `plan_id` is allocated before I/O. `--slot` and `--pair` are mutually exclusive: `--pair` takes exactly the two physical roots of one directory pair, without the other mirrors of the slot. `--include-deletes` promotes only sealed previews whose scoped absence proof is fresh and verified; promoted actions are indexed after all COPY actions in `sync_steps`. `catalog sync apply` accepts only `plan_id` (positionally or via `--plan-id`), revalidates the sealed plan, configuration, source facts and target absence before the first write, then executes COPY and DELETE actions through the `pending -> running -> done|failed|uncertain` ledger. A DELETE plan also requires `--confirm-deletes`; without it the command fails before creating an apply task. `catalog sync inspect` reads `sync_plans`/`sync_steps` without devices or transports. Re-applying a consumed plan is `sync_plan_consumed`.

### Explicit deletion

Deletion is a separate hard-delete path; it is never inferred from a sync plan. `catalog omni-delete` seals an OmniDelete artifact for one track. `deletion apply` / `resume` require `--confirm`, execute M3U8 rewrites first, then audio unlinks, then one catalog transaction, and record every step in `deletion_plans` / `deletion_steps`. `deletion inspect` is read-only; `--observe` records read-only observations of uncertain targets.

`catalog delete-device` removes one exact audio file and its managed M3U8 references on one device while keeping catalog rows; `playlists delete-device` removes one managed `.m3u8` file while keeping playlist rows. `catalog delete-db` / `playlists delete-db` remove catalog rows only, never files. OmniDelete is controlled by `deletion.omni.matched_copies`: `off` deletes the selected track only, `accepted` also deletes accepted catalog matches, and `sha256` (default) deletes only accepted matches with the same complete SHA-256. Missing full hashes never trigger a new hash just to authorize deletion. External or unmanaged locations are kept with the `unmanaged_locations_kept` warning. `deletion.playlists.purge=false` skips M3U8 rewrites but still removes playlist positions; `unsupported=preserve` keeps unsupported M3U8 lines and emits `unsupported_lines_preserved`.

### Full sync

`sync run` is the composed full-sync entry point. It reserves the pair, performs a read-only two-stage catalog/playlist plan and a separate immutable deletion plan, and runs nothing destructive unless the plan has no deletion targets or `--confirm-deletes` is present. On confirmation one `full_sync` task stores/claims both subplans, executes catalog COPY, playlist writes, OmniDelete files/purges and the final catalog transaction through `full_sync_runs` / `full_sync_actions`, and reports one terminal summary. A partial or interrupted run is never resumed; run a new `sync run`. Exit codes: `0` complete, `2` invalid input/missing `--confirm-deletes`, `3` blocker/partial/incomplete, `4` failed/interrupted, `5` reservation busy, `130` cancelled. A stale single-location catalog target owner is safely merged during the copy run: its playlist references move to the copied source track, the stale row is removed and no audio file is deleted; it does not require `--confirm-deletes`. Playlist plan schema v2 remains applicable; full sync uses v3 with projected COPY guards. With `full_sync.missing_playlists: report|delete`, a proven-absent master playlist becomes informational or is deleted with its follower copy; `delete` runs the guarded `playlist_delete` action after playlist purges, removes catalog playlist rows in the final transaction and then removes or disables the pair configuration with compare-and-swap. If both sides are absent, only verified absence (`cleanup_only`) is executed; a changed or missing pair blocks before any file or database mutation.

## Android setup

File operations never invoke the `adb` CLI. Install platform-tools separately and use the explicit setup helper:

```bash
uv run python scripts/adb_setup.py start-server
uv run python scripts/adb_setup.py pair --pair-address 192.0.2.10:37000
uv run python scripts/adb_setup.py connect --address 192.0.2.10:5555
uv run python scripts/adb_setup.py status
```

`usb-tcpip` requires `--yes`, an explicit `--serial` when several devices are attached, and should be used only on a trusted network. Return the device to USB with `scripts/adb_setup.py usb --serial SERIAL`. The pairing code is read interactively and passed on stdin; it is never placed in argv or logs.

Hardware checks are opt-in and create only disposable subdirectories below the supplied root:

```bash
SYNCOPE_ANDROID_SERIAL=emulator-5554 \
SYNCOPE_ANDROID_ROOT=/sdcard/Download \
SYNCOPE_HARDWARE_MEDIA_DIR=/path/to/local/music \
  uv run pytest tests/integration/adb -m hardware
```

`SYNCOPE_HARDWARE_MEDIA_DIR` is required only by the real-media hardware checks. Without the hardware environment variables the opt-in checks are skipped.

## Development

```bash
uv sync --locked        # install the exact lockfile versions into .venv
uv run ruff check .     # lint
uv run ruff format --check . # formatting
uv run mypy             # type-check (strict)
uv lock --check              # verify uv.lock matches pyproject.toml
uv run mypy --platform linux # catch Linux-only type errors on Windows
uv run pytest           # tests
```

`--locked` keeps local installs reproducible from `uv.lock`; `uv lock --check` verifies the lock still matches `pyproject.toml`. The same suite runs in CI on Windows and Linux. Windows filesystem-adapter tests and ADB hardware tests are skipped automatically on Linux/without an opted-in device; no platform-specific test is expected to fail the Linux job.

## Documentation

- Project map (EN): [`docs/project-map.md`](docs/project-map.md)
- Base concept (RU): [`docs/базовая концепция.md`](docs/%D0%B1%D0%B0%D0%B7%D0%BE%D0%B2%D0%B0%D1%8F%20%D0%BA%D0%BE%D0%BD%D1%86%D0%B5%D0%BF%D1%86%D0%B8%D1%8F.md)
- ADRs (EN): [`docs/adr/README.md`](docs/adr/README.md)
- Full-sync decision: [`docs/adr/0033-full-sync.md`](docs/adr/0033-full-sync.md)
- Missing playlist cleanup decision: [`docs/adr/0034-playlist-missing-cleanup.md`](docs/adr/0034-playlist-missing-cleanup.md)
- Portable playlist creation decision: [`docs/adr/0035-playlist-exclusive-claim-create.md`](docs/adr/0035-playlist-exclusive-claim-create.md)

## License

MIT License. See [LICENSE](LICENSE). Copyright (c) 2026 Ynden4.
