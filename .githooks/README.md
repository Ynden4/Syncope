# Git hooks

Tracked hooks live here so every clone can use the same quality gates.

Enable them once per clone:

```sh
git config core.hooksPath .githooks
chmod +x .githooks/pre-push
```

On Windows the `chmod` line is not needed; Git for Windows executes the hook
through its bundled shell.

`pre-push` runs the checks from `.github/workflows/quality.yml`:

1. `uv run --no-sync ruff check .`
2. `uv run --no-sync ruff format --check .`
3. `uv run --no-sync mypy`
4. `uv run --no-sync mypy --platform linux` (catches Linux-only CI errors on Windows)
5. `uv run --no-sync pytest`

The hook uses the current virtual environment; run `uv sync --locked` first if
dependencies are missing. A failed check blocks the push.

`git push --no-verify` bypasses local hooks, and CI still runs on every push.
For server-side enforcement, enable a GitHub ruleset or branch protection that
requires the `Quality / checks` status checks and disallows direct pushes to
protected branches.
