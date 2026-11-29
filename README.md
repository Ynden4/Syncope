# Syncope

[English](README.md) | [Русский](README.ru.md)

Local async service for cataloging, intelligent deduplication and cross-platform synchronization of a music library between a Windows PC and an Android device (via ADB), with playlist management.

> **Status:** early development. Implemented: the domain layer, architecture documentation, tooling, the Windows filesystem and Android ADB transports, persistence and configuration, read-only device scans, music catalog ingestion, playlist ingestion, matching, playlist pair discovery, scoped playlist sync with guarded creation and link persistence, the durable task journal, and sealed create-only synchronization planning/apply with an inspectable step ledger. Deletion, the Telegram UI and download plugins are not implemented yet.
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

## Configuration

`config/config.yaml` is the single source of truth for general settings. It is validated by strict pydantic schemas and can be edited both by hand and by the bot; programmatic changes atomically replace only the affected branch and preserve comments outside it. `devices.items` is a list of descriptors discriminated by `kind`, so any number of Windows and Android devices is supported; `devices.master` is a device id or `bidirectional`. Two settings live in separate files because they are machine-specific or auto-generated:

- `config/directory_pairs.yaml` — library roots mapped between devices by device id (`targets`, `playlist_targets`, `paths`, `roles`, `excluded`). This file is maintained manually. `roles` (`tracks`/`playlists`) apply to the deepest matching root; omitted roles mean both. `targets` must name an existing tracks-role root, `playlist_targets` a playlists-role root; both are optional for a playlist-only device. Device `excluded` folders apply regardless of role.
- `config/playlist_pairs.yaml` — playlist pairs with an optional `master` device and one or more refs. It is populated by `playlists discover --save` or by a confirmed `playlists sync apply`; new auto pairs start with `master: null`, manual edits (`source: manual`) are preserved, and created pairs use `matched_by: created` with `confidence: null`. A pair may start with only one ref; `playlists.create_missing: true` creates the missing copy and compare-and-swap adds the second ref after a verified publish.

Bootstrap the working files from the shipped examples:

```bash
cp config/config.example.yaml config/config.yaml
cp config/directory_pairs.example.yaml config/directory_pairs.yaml
cp config/playlist_pairs.example.yaml config/playlist_pairs.yaml
cp .env.example .env
```

The working files are gitignored; only the examples are committed. Secrets (the Telegram token and future plugin tokens) belong in `.env`, never in YAML. Relative paths are resolved from the project root, not from the process working directory. Non-standard locations can be selected with `SYNCOPE_CONFIG`, `SYNCOPE_DIRECTORY_PAIRS` and `SYNCOPE_PLAYLIST_PAIRS`; `SYNCOPE_DATABASE_URL` and `SYNCOPE_ANDROID_SERIAL` override the database URL and the serial of the single enabled Android device at runtime without changing the file.

## Foreground CLI

The implemented slice is a headless foreground CLI. Apply the schema and run commands from the project root:

```bash
uv run alembic upgrade head
uv run python -m syncope.main devices list
uv run python -m syncope.main scan pc
uv run python -m syncope.main catalog scan pc
uv run python -m syncope.main catalog list --limit 50
uv run python -m syncope.main playlists scan pc
uv run python -m syncope.main playlists list --limit 50
uv run python -m syncope.main playlists discover --left-device pc --right-device phone --json
uv run python -m syncope.main playlists sync plan --left-device pc --right-device phone --json
uv run python -m syncope.main playlists sync apply <32 hex> --json
uv run python -m syncope.main playlists sync inspect <32 hex> --json
uv run python -m syncope.main matching run --local-device pc --remote-device phone
uv run python -m syncope.main sync plan --left-device pc --right-device phone --slot music
uv run python -m syncope.main sync apply --plan-id <32 hex> --json
uv run python -m syncope.main sync inspect --plan-id <32 hex> --json
uv run python -m syncope.main tasks list
```

Synchronization is fail-stop and create-only: `sync plan` stores a sealed plan, `sync apply` accepts only its `plan_id`, never a plan file, and performs COPY actions through the durable `sync_steps` ledger. Deletion candidates are reported as `delete_previews` and are never executed in this slice. `sync inspect` reads the stored plan and step ledger without devices or transports.

`scan DEVICE` takes the read-only device snapshot. `catalog scan DEVICE` parses metadata, hashes eligible audio and stores tracks; audio outside `tracks`-role roots is skipped before I/O. `playlists scan DEVICE` imports `.m3u8` files only from `playlists`-role roots and resolves entries only against tracks already in the catalog: run `catalog scan` first; missing tracks are reported as diagnostics and are never created by playlist import. A nested playlist-only root is never treated as a music root, and an entry may point from a playlist root into a tracks root but not the reverse. Android playlist entries written with `/sdcard`, `/storage/self/primary` or `/mnt/sdcard` are normalized to the storage path used by the configured roots before matching. Read commands do not acquire a transport or the executor lock. Add `--json` for UTF-8 JSON output. Exit codes: `0` success, `2` invalid input or unknown id, `3` partial scan/uncertain apply, `4` transport/database/journal failure, `5` executor busy, `130` cancelled.

### Playlist sync

`playlists discover` performs a read-only name/content trace and prints proposals (including ambiguous and unverified ones). `--save` appends only eligible auto pairs with `master: null`; `--accept-unverified` explicitly confirms unverified name matches. Existing manual, master, disabled and created rows reserve their physical sides; nothing is written without `--save`.

`playlists sync plan` stores a sealed v2 plan without touching either device. `--pair` restricts the plan to one pair id. With `playlists.create_missing: true`, the planner may create a missing copy from the sole valid source copy of an enabled pair, or synthesize a pair for a genuinely unpaired playlist when the live listing matches the catalog and discovery has no proposal for it. An explicit ref wins over mapping; otherwise the missing path follows the same directory pair id with the `playlists` role, then `playlist_targets`, preserving subfolders and the source basename. In `master` mode the source must be the leader; in `bidirectional` either absent side may be created. Empty sources render a valid `#EXTM3U`; unresolved entries block the whole create. Pairs that are missing both sides, unknown/occupied destinations, collisions and ambiguous discovery get an issue and no action.

`playlists sync apply` accepts only a stored `plan_id`. It re-reads the pair store and config fingerprint, preflights applicability before starting each ledger step, rechecks the target before dispatch, verifies the published bytes and only then persists the pair link with compare-and-swap. Only replacement steps carry a backup; create steps have `backup = NULL`. Windows uses a guarded parent chain plus `rename_without_replacing`; Android uses a verified same-directory hard-link publication, never `mv -n`, a direct `push` or a partially visible copy. A missing safe primitive yields `create_unavailable`. If dispatch cannot be proven or the YAML link cannot be saved, the apply stops with `uncertain` (`create_uncertain` / `playlist_link_unsaved`) and never retries the publish. `playlists sync inspect` reads the ledger and current bytes without devices (optionally exporting stored replace backups), reports `published`/`absent`/`divergent`/`unknown`, `link_state` (`saved`/`missing`/`not_required`) and backup availability.

`sync plan` creates a durable `sync_plan` task, observes both sides and stores a sealed JSON plan in `sync_plans`; `plan_id` is allocated before I/O. `--slot` and `--pair` are mutually exclusive: `--pair` takes exactly the two physical roots of one directory pair, without the other mirrors of the slot. `sync apply` accepts only `plan_id` (positionally or via `--plan-id`), revalidates the sealed plan, configuration, source facts and target absence before the first write, then performs COPY actions through the `pending -> running -> done|failed|uncertain` ledger; deletion is never executed and `delete_previews` are printed as `would delete ... (not executed)`. `sync inspect` reads `sync_plans`/`sync_steps` without devices or transports. Re-applying a consumed plan is `sync_plan_consumed`.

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
SYNCOPE_ANDROID_SERIAL=emulator-5554 SYNCOPE_ANDROID_ROOT=/sdcard/Download \
  uv run pytest tests/integration/adb -m hardware
```

## Development

```bash
uv sync                 # install dependencies into .venv
uv run ruff check .     # lint
uv run ruff format --check . # formatting
uv run mypy             # type-check (strict)
uv run pytest           # tests
```

## Documentation

- Project map (EN): [`docs/project-map.md`](docs/project-map.md)
- Base concept (RU): [`docs/базовая концепция.txt`](docs/%D0%B1%D0%B0%D0%B7%D0%BE%D0%B2%D0%B0%D1%8F%20%D0%BA%D0%BE%D0%BD%D1%86%D0%B5%D0%BF%D1%86%D0%B8%D1%8F.txt)
- ADRs (EN): [`docs/adr/README.md`](docs/adr/README.md)

## License

No license has been selected yet; the empty LICENSE file does not grant usage rights.
