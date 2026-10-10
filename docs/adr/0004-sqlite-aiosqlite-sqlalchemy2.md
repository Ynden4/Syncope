# ADR-0004: Persistence — SQLite + SQLAlchemy 2.0 + Alembic

- **Status:** Accepted
- **Date:** 2026-10-10
- **Source:** `docs/базовая концепция.txt` (RU), §2 (database and persistence), §4.1

## Context

The media catalog (tracks, hashes, device presence, playlists) must be persisted locally without operating a DBMS, while still allowing controlled schema evolution.

## Decision

- Database: **SQLite** via `aiosqlite` (file `data/syncope.sqlite3`).
- ORM: **SQLAlchemy 2.0** — `DeclarativeBase`, `AsyncSession`, modern annotations.
- The **Data Mapper** pattern: SQLAlchemy models in `db/models` are isolated from domain entities; mapping lives in `db/mappers`, access lives in `db/repositories`.
- Schema migrations: **Alembic** (`db/migrations/versions`).
- Soft delete: the `is_deleted` flag participates in synchronization queries (see ADR-0011).
- Configuration is **not** stored in the DB — only in `config.yaml` (ADR-0005).

## Consequences

**Benefits:**

- Zero-deployment local database (a single file), fully async access.
- Migrations make schema evolution controlled.

**Trade-offs:**

- SQLite: single writer, no network access — acceptable for a local service.
- Two model layers (domain + ORM) imply manual mapping and tests for it.
