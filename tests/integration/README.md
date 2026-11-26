# Integration tests

Integration tests are grouped by the boundary they exercise:

- `application/` — application services over SQLite/unit-of-work and runtime composition.
- `db/` — schema, migrations and repositories.
- `fs/` — filesystem adapters and safety checks.
- `adb/` — ADB transport integration.
- `config/`, `yaml/` — config loading and validation.
- `logging/`, `metadata/` — logging and tag/metadata integration.

The `.gitkeep` file only keeps the top-level directory in Git; it is not a test
module. Run the whole suite from the project root with `uv run pytest -q`.
