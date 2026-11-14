# ADR-0002: Async-first Runtime Model

- **Status:** Accepted — amended by [ADR-0016](0016-python312-runtime.md) (runtime baseline raised to Python 3.12+); ADB transport bullet superseded by [ADR-0021](0021-android-transport-async-adbutils.md); lifecycle clarified by [ADR-0026](0026-application-tasks-device-slice.md)
- **Date:** 2026-10-10
- **Source:** `docs/базовая концепция.txt` (RU), §1 (key paradigms), §2 (stack)

## Context

Library operations are long-running: scanning, hashing, ADB file transfers, network downloads. The control panel must stay responsive the whole time, while background tasks run in parallel.

## Decision

- Runtime: **Python 3.12+** (originally 3.11+; raised by [ADR-0016](0016-python312-runtime.md)).
- A fully non-blocking I/O model:
  - DB: `aiosqlite` + SQLAlchemy `AsyncSession`;
  - network: `aiohttp`;
  - external CLI (`yt-dlp`): `asyncio.subprocess`; ADB transport: `pure-python-adb-reborn` (ADR-0016);
  - filesystem: `pathlib.Path` (+ `asyncio.to_thread` for synchronous APIs).
- A single application event loop is started in `bootstrap` / `main`.
- [ADR-0026](0026-application-tasks-device-slice.md) defines the current foreground
  CLI lifecycle: manager-owned workers, coalesced progress, cancellation and
  awaited cleanup. One executor per ordinary file-backed SQLite database is
  enforced outside the manager; concurrent history reads do not run recovery.
  Async workers do not imply a daemon or work surviving process exit.
- Known blocking libraries (e.g. `mutagen`) are called via `asyncio.to_thread`.
- Parallelism of long-running operations is configured in `config.yaml` (e.g. `concurrent_cache_workers` for the caching pool).

## Consequences

**Benefits:**

- The UI and background tasks never block each other; natural worker concurrency.

**Trade-offs:**

- Blocking calls must never appear in handlers — this requires discipline and code review.
- Async chains are harder to debug (race conditions, task cancellation).
