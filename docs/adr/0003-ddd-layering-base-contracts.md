# ADR-0003: DDD Layering and Base* Contracts

- **Status:** Accepted
- **Date:** 2026-10-10
- **Source:** `docs/базовая концепция.txt` (RU), §1 (DDD & Data Mapper), §4 (domain model)

## Context

The system combines heterogeneous transport mechanisms (Windows FS, ADB), an ORM, external services and a UI. Without strict boundaries, dependencies sprawl and hyper-configurability turns into chaos.

## Decision

Layered structure of `src/syncope`:

- **`domain/`** — entities and rules (`Base*` contracts), no infrastructure dependencies: `tracks`, `playlists`, `devices`, `paths`, `matching`, `sync`, `deletion`, `snapshots`, `sources`.
- **`application/`** — use cases/services: `catalog`, `matching`, `sync`, `deletion`, `playlists`, `library`, `devices`, `reports`, `settings`, `tasks`, `dto`.
- **`infra/`** — adapters: `adb`, `fs`, `hashing`, `metadata`, `http`, `cache`, `proc`, `i18n`.
- **`db/`** — `models` / `mappers` / `repositories` (the **Data Mapper** pattern: domain objects do not know the ORM) + `migrations`.
- **`ui/`**, **`plugins/`** — interfaces and extensions.
- **`core/`** — events and the i18n port; **`config/`** — YAML Engine; **`bootstrap/`** — composition root.

The abstract contract classes `Base[Name]` (`BaseTrack`, `BasePlaylist`, `BaseDevice`, `BaseSource`, `BaseDownloader`, …) are an open list: it grows as services are decomposed. DTOs in `application/dto` are an anti-corruption layer for UI and reports.

## Consequences

**Benefits:**

- Domain and use cases are testable without hardware and Telegram; adapters are replaceable.
- A clear place for every new module.

**Trade-offs:**

- More code and ceremony (domain ↔ ORM ↔ DTO mapping).
- Architectural discipline is required: dependencies point "inwards" only (infra → application → domain).
