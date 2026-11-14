# ADR-0013: Localization via Fluent (i18n)

- **Status:** Accepted; clarified by [ADR-0026](0026-application-tasks-device-slice.md) (technical English CLI, localized UI deferred)
- **Date:** 2026-10-10
- **Source:** `docs/базовая концепция.txt` (RU), §2 (stack); structure of `core/i18n`, `infra/i18n`

## Context

Bot and report texts must be localizable and not smeared across the code. At the same time, domain and application services must not depend on a concrete localization library. The project targets both Russian- and English-speaking audiences.

## Decision

- **`core/i18n`** — the transport port (translation contract, locale resolution). **No external dependencies.**
- **`infra/i18n`** — an adapter based on **`fluent-runtime`** (Fluent / `.ftl` format).
- Locale files: `ui/telegram/locales` (interface texts) and `application/reports/locales` (report texts); user-facing errors are also mapped to Fluent keys (e.g. `errors.*`).
- Locale selection is a user/config setting; the fallback locale lives in config.
- The minimal ADR-0026 CLI uses technical English messages and versioned JSON
  payloads without Fluent initialization. This scoped exception does not change
  the future bot/report localization policy or add Fluent to application services.

## Consequences

**Benefits:**

- Domain and application know nothing about Fluent; the localization backend is swappable.
- Fluent provides plurals and contextual forms without reinventing wheels.

**Trade-offs:**

- Translation keys must be kept in sync between code and `.ftl` files.
- `fluent-runtime` is a runtime dependency of the infrastructure layer only.
