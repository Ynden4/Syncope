# Syncope

[English](README.md) | [Русский](README.ru.md)

Local async service for cataloging, intelligent deduplication and cross-platform synchronization of a music library between a Windows PC and an Android device (via ADB), with playlist management.

> **Status:** early development. Implemented: the domain layer, architecture documentation, tooling, the Windows filesystem and Android ADB transports, persistence and configuration, read-only device scans, music catalog ingestion, playlist ingestion, matching, the durable task journal, and sealed create-only synchronization planning/apply with an inspectable step ledger. Deletion, the Telegram UI and download plugins are not implemented yet.
>
> **Android completeness:** library scans are deliberately conservative. A sync `DONE` frame does not prove a successful `opendir`/`readdir`, so Android library snapshots stay partial and cannot justify automatic destructive reconciliation. Supported profiles require both `stat_v2` and `ls_v2`; the transport is a safe partial transport, not a confirmed-complete one.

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

- `config/directory_pairs.yaml` — library roots mapped between devices by device id (`targets`, `paths`, `excluded`). This file is maintained manually.
- `config/playlist_pairs.yaml` — playlist pairs with an optional `master` device. It is populated automatically during the first playlist matching; new auto pairs start with `master: null`, and manual edits (`source: manual`) are preserved by later auto-merges.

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
uv run python -m syncope.main matching run --local-device pc --remote-device phone
uv run python -m syncope.main sync plan --left-device pc --right-device phone --slot music
uv run python -m syncope.main sync apply --plan-id <32 hex> --json
uv run python -m syncope.main sync inspect --plan-id <32 hex> --json
uv run python -m syncope.main tasks list
```

Synchronization is fail-stop and create-only: `sync plan` stores a sealed plan, `sync apply` accepts only its `plan_id`, never a plan file, and performs COPY actions through the durable `sync_steps` ledger. Deletion candidates are reported as `delete_previews` and are never executed in this slice. `sync inspect` reads the stored plan and step ledger without devices or transports.

`scan DEVICE` takes the read-only device snapshot. `catalog scan DEVICE` parses metadata, hashes eligible audio and stores tracks. `playlists scan DEVICE` imports `.m3u8` files from the configured roots and resolves entries only against tracks already in the catalog: run `catalog scan` first; missing tracks are reported as diagnostics and are never created by playlist import. Android playlist entries written with `/sdcard`, `/storage/self/primary` or `/mnt/sdcard` are normalized to the storage path used by the configured roots before matching. Read commands do not acquire a transport or the executor lock. Add `--json` for UTF-8 JSON output. Exit codes: `0` success, `2` invalid input or unknown id, `3` partial scan, `4` transport/database/journal failure, `5` executor busy, `130` cancelled.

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
