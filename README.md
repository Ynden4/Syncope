# Syncope

[English](README.md) | [Русский](README.ru.md)

Local async service for cataloging, intelligent deduplication and cross-platform synchronization of a music library between a Windows PC and an Android device (via ADB), with playlist management.

> **Status:** early development. The domain layer with unit tests, architecture documentation, tooling, the Windows filesystem transport and the Android ADB transport are in place; persistence, application services and engines are not implemented yet.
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
└── ui/telegram/   # bot: dialogs, keyboards, middlewares, presenters, locales
tests/             # unit / integration / e2e + factories & fixtures
docs/adr/          # architectural decision records (EN)
```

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

- Base concept (RU): [`docs/базовая концепция.txt`](docs/%D0%B1%D0%B0%D0%B7%D0%BE%D0%B2%D0%B0%D1%8F%20%D0%BA%D0%BE%D0%BD%D1%86%D0%B5%D0%BF%D1%86%D0%B8%D1%8F.txt)
- ADRs (EN): [`docs/adr/README.md`](docs/adr/README.md)

## License

No license has been selected yet; the empty LICENSE file does not grant usage rights.
