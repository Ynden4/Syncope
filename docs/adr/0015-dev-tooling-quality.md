# ADR-0015: Development Tooling and Quality Profile

- **Status:** Accepted
- **Date:** 2026-10-10
- **Source:** `docs/базовая концепция.txt` (RU), §2 (runtime); structure of `tests/`

## Context

The project starts from scratch, and the quality profile (linting, typing, tests, reproducible environment) is best fixed from day one rather than introduced post factum.

## Decision

- **Environment and dependencies:** `uv` (`pyproject.toml` + `uv.lock`), Python 3.12+ (raised from 3.11 by [ADR-0016](0016-python312-runtime.md)).
- **Linting and formatting:** `ruff` (config in `pyproject.toml`: `target-version = py312`, `line-length = 120`, first-party `syncope`, rules E/W/F/I/N/UP/B/A/C4/SIM/RUF).
- **Typing:** `mypy` in `strict` mode, `mypy_path = src`, the `pydantic.mypy` plugin.
- **Tests:** `pytest` + `pytest-asyncio` (`asyncio_mode = auto`). Development dependencies live in `[dependency-groups] dev`, not in runtime.
- **Test pyramid:**
  - `tests/unit` — domain, application, config, infra;
  - `tests/integration` — adb, db, fs, metadata, yaml;
  - `tests/e2e` — catalog, sync_scenarios, telegram_ui;
  - `tests/factories` and `tests/fixtures` (audio, configs, m3u8) — test data.

## Consequences

**Benefits:**

- A single reproducible quality profile from the first commit; the CI profile equals the local one.

**Trade-offs:**

- `strict` mypy requires annotations from the very beginning (the price of strictness).
- ruff replaces the black/isort/flake8 trio — the team must adopt its conventions.
