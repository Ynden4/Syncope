# ADR-0018: Persistence as a Dedicated Top-Level Layer (`syncope/db/`)

- **Status:** Accepted (clarifies [ADR-0003](0003-ddd-layering-base-contracts.md) and [ADR-0004](0004-sqlite-aiosqlite-sqlalchemy2.md); the directory state that placed the layer at `infra/db/` is superseded); clarified by [ADR-0020](0020-domain-safety-and-identity.md) (UnitOfWork and repository mutations); amended by [ADR-0026](0026-application-tasks-device-slice.md) (application-owned persistence contracts)
- **Date:** 2026-10-13
- **Source:** project decision; structure review of 2026-10-13

## Context

ADR-0003 defines `db/` (`models` / `mappers` / `repositories` + `migrations`) as a top-level layer of `src/syncope`, and ADR-0004 refers to it as `db/models`, `db/mappers`, `db/migrations/versions`. However, the actual directory tree placed the persistence package at `src/syncope/infra/db/`, while the `infra/` list in ADR-0003 never included `db`. Two candidate placements existed:

1. **`infra/db/`** — persistence as one infrastructure adapter among others;
2. **`syncope/db/`** — persistence as a dedicated top-level layer (as the existing records describe).

ADR-0003 and ADR-0004 (plus both READMEs) already describe placement 2, so placing the code at `infra/db/` was a structural drift, not a decision.

## Decision

- Persistence is a **dedicated top-level layer**: `src/syncope/db/` with subpackages `models` / `mappers` / `repositories` + `migrations/versions` (Data Mapper, ADR-0004).
- The directory `src/syncope/infra/db/` is removed; no code imports referenced it, so the move is a pure rename.
- Dependency direction is explicit (extends ADR-0003):
  - `db` may depend on `domain` (entities, ports), application-owned persistence contracts/DTOs/errors (ADR-0026), and SQLAlchemy/Alembic runtime libraries;
  - `db` must **not** depend on application orchestration, `infra`, `ui`, `plugins`, `config`, or `bootstrap`;
  - `application` consumes persistence **only through repository ports** (repository interfaces live in `application` or `domain`, implementations — in `db/repositories`).
- The accidental top-level naming collision with `src/syncope/config/` (a *package*, not the `config/config.yaml` directory) is accepted as-is: `syncope.config` is the YAML Engine package, `syncope.db` is the persistence layer.

## Consequences

**Benefits:**

- Code matches the accepted records (ADR-0003, ADR-0004, READMEs) — the documented layout is now literally true.
- The persistence layer is visually equal to `domain` / `application` / `infra`, reflecting that the catalog is the heart of the service.
- Repository ports/implementations stay split by construction, so swapping SQLite for another store touches only `db/`.

**Trade-offs:**

- Persistence no longer sits among the other `infra/*` adapters, so `infra/` is no longer "everything external" — the exception is documented here.
- Repository interface placement (`application` vs `domain`) remains a per-case decision. Task journal/UoW ports belong to `application/tasks`, their DTOs to `application/dto`, and SQL implementations to `db` (ADR-0026); domain stays independent of both application and ORM.
