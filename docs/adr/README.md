# Architectural Decision Records (ADRs)

The records are derived from [`../базовая концепция.txt`](../%D0%B1%D0%B0%D0%B7%D0%BE%D0%B2%D0%B0%D1%8F%20%D0%BA%D0%BE%D0%BD%D1%86%D0%B5%D0%BF%D1%86%D0%B8%D1%8F.txt) (RU, "Base Concept"). The source document is not edited: changes to the specified stack are captured in separate ADRs (see 0014).

**Language policy:** ADRs are written in English as the single canonical language of engineering records. User-facing documentation is bilingual: [README.md](../../README.md) (EN) / [README.ru.md](../../README.ru.md) (RU). Bot UI and reports are localized via Fluent (see [ADR-0013](0013-i18n-fluent.md)).

| # | Decision | Status |
|---|----------|--------|
| [0001](0001-headless-core-telegram-ui.md) | Headless core with an isolated Telegram UI | Accepted |
| [0002](0002-python311-async-first.md) | Async-first on Python 3.11+ | Accepted |
| [0003](0003-ddd-layering-base-contracts.md) | DDD layering and `Base*` contracts | Accepted |
| [0004](0004-sqlite-aiosqlite-sqlalchemy2.md) | Persistence: SQLite + SQLAlchemy 2.0 + Alembic | Accepted |
| [0005](0005-yaml-config-source-of-truth.md) | `config.yaml` — single source of truth (YAML Engine) | Accepted |
| [0006](0006-basetrack-metadata-hashing.md) | BaseTrack: metadata via mutagen and triple identification | Accepted |
| [0007](0007-baseplaylist-m3u8-paths.md) | BasePlaylist: `.m3u8` and path normalization | Accepted |
| [0008](0008-basedevice-adb-cache-pool.md) | BaseDevice: WindowsDevice and AndroidDevice (ADB-only) | Accepted |
| [0009](0009-configurable-match-pipeline.md) | Configurable Match Pipeline | Accepted |
| [0010](0010-sync-topology-file-structure.md) | Synchronization topology and file layout | Accepted |
| [0011](0011-omni-delete.md) | Omni-Delete: cross-cutting track deletion | Accepted |
| [0012](0012-plugin-extension-points.md) | Extension modules: BaseSource / BaseDownloader | Accepted (contract) |
| [0013](0013-i18n-fluent.md) | Localization via Fluent (core port / infra adapter) | Accepted |
| [0014](0014-reporting-stack-matplotlib-openpyxl.md) | Reporting stack: matplotlib + openpyxl instead of pandas | Accepted (stack change) |
| [0015](0015-dev-tooling-quality.md) | Development tooling and quality profile | Accepted |

Record format — the classic ADR: **Status / Context / Decision / Consequences**.
