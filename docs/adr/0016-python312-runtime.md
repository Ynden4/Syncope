# ADR-0016: Runtime Baseline — Python 3.12+ (pure-python-adb-reborn)

- **Status:** Accepted (amends [ADR-0002](0002-async-first-runtime.md); original motivation superseded by [ADR-0021](0021-android-transport-async-adbutils.md) — the baseline stands)
- **Date:** 2026-10-10
- **Source:** project decision; requirement of `pure-python-adb-reborn`

## Context

The project adopted `pure-python-adb-reborn` as its ADB client (see [ADR-0017](0017-android-transport-ppadb.md)). The library requires **Python 3.12+**, while the project baseline so far was Python 3.11+ (ADR-0002). The project `.venv` already runs Python 3.12, and §2 of `docs/базовая концепция.txt` states "Python 3.12+".

## Decision

- The runtime baseline is raised to **Python 3.12+**: `requires-python = ">=3.12"` in `pyproject.toml`.
- Tooling follows the baseline: `ruff` `target-version = "py312"`, `mypy` `python_version = "3.12"`.
- Python 3.11 is no longer supported.

## Consequences

**Benefits:**

- The codebase may freely use Python 3.12 features (e.g. the `type` statement).
- Runtime and toolchain requirements stay consistent in one place (`pyproject.toml`).

**Trade-offs:**

- Environments pinned to Python 3.11 cannot run the project.
