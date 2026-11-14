# ADR-0005: config.yaml — Single Source of Truth (YAML Engine)

- **Status:** Accepted; implemented by [ADR-0025](0025-config-schema-and-atomic-updates.md), clarified by [ADR-0026](0026-application-tasks-device-slice.md) (frozen device registry)
- **Date:** 2026-10-10
- **Source:** `docs/базовая концепция.txt` (RU), §3 (configuration subsystem)

## Context

The key paradigm of the project is hyper-configurability: the behavior of every system node (matching strategies, download pools, master device, directory layout) must be defined by a granular config. A flat `.env` or settings stored in the DB do not fit.

## Decision

- The central source of truth is the structured **`config/config.yaml`**. `.env` is for secrets only (e.g. the bot token).
- Parser: **`ruamel.yaml`** — preserves formatting, ordering and comments on write.
- Schema validation in the codebase: **`pydantic`**.
- **Two-way synchronization:** the file is editable both manually in a text editor and programmatically via the bot's Settings UI; the bot atomically rewrites only the affected branch of the tree.
- Granular sections (example, not exhaustive):
  - **hashing** — chunk size for hashing (in KB or the whole file), `concurrent_cache_workers`;
  - **matching** — a dynamic list of rules with priorities, weights and `enabled: true/false`;
  - **file_structure** — target placement mode: `flat` / `preserve_tree` (later: tag-based templates);
  - **devices** — arbitrary descriptors in `devices.items`; master is a device ID or `bidirectional`. Manual directory roots/mappings live in `directory_pairs.yaml` (ADR-0025).

The current CLI slice (ADR-0026) builds a read-only registry from one frozen
runtime snapshot, including disabled devices. No CRUD, settings UI or hot reload
is delivered by this slice. SQLite stores task context/history, never a second
authoritative device registry; YAML edits affect the next launch.

## Consequences

**Benefits:**

- "Config as code": versioned, human-readable, works without rebuilds.
- Settings of any engine change without code changes.

**Trade-offs:**

- Strict validation on every load (pydantic) and careful concurrent writes (atomic file replace / file locking) are required.
- Manual edits can break the schema — the system must fail with clear diagnostics.
