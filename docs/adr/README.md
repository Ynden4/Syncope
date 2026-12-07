# Architectural Decision Records (ADRs)

The records are derived from [`../базовая концепция.txt`](../%D0%B1%D0%B0%D0%B7%D0%BE%D0%B2%D0%B0%D1%8F%20%D0%BA%D0%BE%D0%BD%D1%86%D0%B5%D0%BF%D1%86%D0%B8%D1%8F.txt) (RU, "Base Concept"). The source document is not edited: changes to the specified stack are captured in separate ADRs (see 0014).

**Language policy:** ADRs are written in English as the single canonical language of engineering records. User-facing documentation is bilingual: [README.md](../../README.md) (EN) / [README.ru.md](../../README.ru.md) (RU). Bot UI and reports are localized via Fluent (see [ADR-0013](0013-i18n-fluent.md)).

| # | Decision | Status |
|---|----------|--------|
| [0001](0001-headless-core-telegram-ui.md) | Headless core with an isolated Telegram UI | Accepted (clarified by 0026: foreground CLI first) |
| [0002](0002-async-first-runtime.md) | Async-first runtime model (originally Python 3.11+) | Accepted (amended by 0016; ADB transport bullet superseded by 0021; lifecycle clarified by 0026) |
| [0003](0003-ddd-layering-base-contracts.md) | DDD layering and `Base*` contracts | Accepted |
| [0004](0004-sqlite-aiosqlite-sqlalchemy2.md) | Persistence: SQLite + SQLAlchemy 2.0 + Alembic | Accepted |
| [0005](0005-yaml-config-source-of-truth.md) | `config.yaml` → single source of truth (YAML Engine) | Accepted (implemented by 0025; frozen registry clarified by 0026) |
| [0006](0006-basetrack-metadata-hashing.md) | BaseTrack: metadata via mutagen and triple identification | Accepted (amended by 0020) |
| [0007](0007-baseplaylist-m3u8-paths.md) | BasePlaylist: `.m3u8` and path normalization | Accepted (amended by 0020) |
| [0008](0008-basedevice-adb-cache-pool.md) | BaseDevice: WindowsDevice and AndroidDevice (ADB-only) | Accepted (amended by 0017, 0020, 0021, 0022, 0023) |
| [0009](0009-configurable-match-pipeline.md) | Configurable Match Pipeline | Accepted (amended by 0020) |
| [0010](0010-sync-topology-file-structure.md) | Synchronization topology and file layout | Accepted (amended by 0020) |
| [0011](0011-omni-delete.md) | Omni-Delete: cross-cutting track deletion | Accepted (amended by 0020) |
| [0012](0012-plugin-extension-points.md) | Extension modules: BaseSource / BaseDownloader | Accepted (contract) |
| [0013](0013-i18n-fluent.md) | Localization via Fluent (core port / infra adapter) | Accepted (technical English CLI exception clarified by 0026) |
| [0014](0014-reporting-stack-matplotlib-openpyxl.md) | Reporting stack: matplotlib + openpyxl instead of pandas | Accepted (stack change) |
| [0015](0015-dev-tooling-quality.md) | Development tooling and quality profile | Accepted |
| [0016](0016-python312-runtime.md) | Runtime baseline: Python 3.12+ (`pure-python-adb-reborn`) | Accepted (amends 0002; baseline kept, motivation superseded by 0021) |
| [0017](0017-android-transport-ppadb.md) | Android transport: abandoning the `adb` CLI for `pure-python-adb-reborn` | Accepted (amends 0008; client library superseded by 0021) |
| [0018](0018-db-top-level-layer.md) | Persistence as a dedicated top-level layer (`syncope/db/`) | Accepted (clarifies 0003, 0004; clarified by 0020; application-owned ports amended by 0026) |
| [0019](0019-naming-entities-vs-contracts.md) | Naming: plain entity names, `Base*` reserved for contracts | Accepted (clarifies 0003) |
| [0020](0020-domain-safety-and-identity.md) | Domain identity, path safety and explicit operation coverage | Accepted (amends 0006–0011, clarifies 0018; amended by 0022, 0023; amended 2026-11-03; implementation boundaries clarified by 0026) |
| [0021](0021-android-transport-async-adbutils.md) | Android transport: `async_adbutils` replaces `pure-python-adb-reborn` | Accepted (amends 0008, 0017; supersedes the motivation of 0016; amended by 0023) |
| [0022](0022-filesystem-scan-contracts.md) | Filesystem scan contracts, progress and Win32 safety | Accepted (amends 0008, 0020; amended by 0023; amended 2026-11-03; lifecycle clarified by 0026) |
| [0023](0023-android-transport-implementation.md) | Android transport implementation, setup boundary and local backend | Accepted (amends 0008, 0020, 0021, 0022; amended 2026-11-03; lifecycle clarified by 0026) |
| [0024](0024-database-schema-and-query-semantics.md) | Database schema and query semantics | Accepted (implements 0004, 0018, 0020; journal/schema lifecycle amended by 0026) |
| [0025](0025-config-schema-and-atomic-updates.md) | Configuration schema, pair files and atomic updates | Accepted (implements 0005; clarifies 0009, 0010; registry/loading clarified by 0026) |
| [0026](0026-application-tasks-device-slice.md) | Application tasks, durable journal and read-only device slice | Accepted (amends 0018, 0024; clarifies 0001, 0002, 0005, 0013, 0020, 0022, 0023, 0025; amended by 0027) |
| [0027](0027-music-catalog-ingestion-slice.md) | Music catalog ingestion, physical identity and read commands | Accepted (amends 0020, 0026; implements 0004, 0018, 0024; amended by 0028) |
| [0028](0028-catalog-tag-modes-android-partial-reads.md) | Catalog tag modes, Android partial reads and device conflict policy | Accepted (amends 0027; clarifies 0025) |
| [0029](0029-playlist-ingestion-slice.md) | Playlist ingestion, lexical entry resolution and playlist read commands | Accepted (implements 0004, 0018, 0024; amends 0007, 0020, 0026, 0027) |
| [0030](0030-sync-create-only.md) | Frozen sync scope, sealed plans and create-only apply | Accepted (implements 0010, 0024; amends 0026; clarifies 0020, 0028; amended by 0034) |
| [0031](0031-playlist-sync.md) | Playlist synchronization: bytes-first order, sealed plans, guarded replacement | Accepted (implements 0007, 0029; amends 0030; clarifies 0020, 0022; amended by 0034) |
| [0032](0032-explicit-deletion.md) | Explicit deletion: OmniDelete, device-only/DB-only and versioned sync DELETE | Accepted (amends 0011, 0020, 0030; defines the deletion composition boundary) |
| [0033](0033-full-sync.md) | Full sync composition: one preplanned catalog/playlist/delete run | Accepted (supersedes the full-sync boundary of 0032; composes 0010, 0011, 0020, 0026, 0030, 0031; amended by 0034) |
| [0034](0034-playlist-missing-cleanup.md) | Missing playlist entries and master playlist cleanup | Accepted (amends 0030, 0031, 0033; clarifies 0020, 0028) |
| [0035](0035-playlist-exclusive-claim-create.md) | Exclusive-claim playlist creation without hard links | Accepted (amends 0031 decisions 6 and 10) |
Record format — the classic ADR: **Status / Context / Decision / Consequences**.

Accepted decisions are not final verification reports. ADR-0026 distinguishes
the current implementation from outstanding acceptance checks and known gaps.
Relevant records may be revised when justified by the current agreed design;
keep their status, cross-references and this index aligned rather than preserving
obsolete assertions as implementation requirements.
