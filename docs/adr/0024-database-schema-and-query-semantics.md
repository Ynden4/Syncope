# ADR-0024: Database Schema and Query Semantics

- **Status:** Accepted (implements [ADR-0004](0004-sqlite-aiosqlite-sqlalchemy2.md), [ADR-0018](0018-db-top-level-layer.md), [ADR-0020](0020-domain-safety-and-identity.md)); amended by [ADR-0026](0026-application-tasks-device-slice.md) (task journal, application-owned ports and schema lifecycle)
- **Date:** 2026-11-04
- **Source:** project decision; persistence-layer implementation and domain contracts of ADR-0020

## Context

The domain layer is complete, but no persistence implementation existed. The
catalog needs a concrete SQLite schema, reversible domain ↔ ORM mapping,
repository query translation, a transaction boundary and controlled migrations.
The implementation must preserve the distinctions that the domain deliberately
keeps: stable identity vs editable metadata, "not scanned" vs "confirmed
absent", and platform-aware path equality.

## Decision

### Identity and rows

- `tracks` and `playlists` use a surrogate `INTEGER PRIMARY KEY` (`id`) for
  compact references. The domain identities `tracks.track_id` and
  `playlists.playlist_id` are `TEXT NOT NULL UNIQUE` and are never reassigned.
- `tracks.meta_hash` is stored and indexed but **not UNIQUE**: it is only a
  non-unique candidate hint (ADR-0020).
- `tracks.is_deleted` implements soft deletion. `remove_tracks` only sets the
  flag; rows and locations remain until an explicit purge.
- `track_locations` uses `(track_id, device_id, path_key)` as its primary key
  and references `tracks.track_id` with `ON DELETE CASCADE`.
- `playlists` has a separate physical uniqueness key
  `UNIQUE(device_id, location_key)`. `playlist_entries` references
  `playlists.id` with `ON DELETE CASCADE` and `tracks.track_id` with
  `ON DELETE RESTRICT`; `(playlist_id, position)` is the primary key so order
  and repetitions are preserved.

### Presence

`tracks.locations_scanned` distinguishes the two domain states:

- `False` → `Track.locations is None` ("not scanned yet");
- `True` → `frozenset` of `track_locations` rows, including the empty set
  ("confirmed absent").

A row with `locations_scanned = False` and existing location rows is a
`DatabaseMappingError`. The distinction is covered by round-trip tests.

### Location keys

Each location stores `platform` (`windows` / `posix`), `raw_path`, `path_key`,
`path_key_raw` and `path_key_folded`.

- Platform is inferred lexically: a non-empty `PureWindowsPath(raw).drive`
  (drive or UNC) means Windows, otherwise POSIX. A POSIX path beginning with
  `//` is indistinguishable from UNC and is classified as Windows.
- `path_key_raw` uses `/` separators and preserves case; `path_key_folded`
  additionally applies `str.casefold()`.
- `path_key` is the folded key on Windows and the raw key on POSIX.
- Two locations of one track with the same `(device_id, path_key)` are a
  `DuplicateLocationError`.

### Playlist references

Playlists may reference only catalogued tracks. `add_playlists` and
`save_playlists` flush first (so pending tracks in the same UnitOfWork are
visible), check all referenced `track_id` values and raise
`MissingTrackReferenceError` for missing ones. A location move is allowed only
when the target `(device_id, location_key)` is free; otherwise
`PlaylistLocationConflictError` is raised. `remove_playlists` is a hard delete
and relies on the database cascade for entries.

### Query semantics

- Exact name/tag/filename filters compare `*_fold` columns against
  `value.casefold()`, including non-ASCII text.
- Regex filters use Python syntax. Candidate values are read from SQLite, then
  `re.search` runs in a short-lived subprocess worker (`_regex_worker.py`,
  stdlib only) with a 2.0-second deadline. A timeout kills the worker and
  raises `RegexExecutionTimeoutError`; worker failures raise
  `RegexWorkerError`.
- Regex execution is two-phase: candidates → subprocess → matched surrogate IDs
  in the connection-local temp table `_syncope_regex_ids` → final SQL with
  sorting and limit. This avoids SQLite's variable limit and a huge `IN` list.
- Regex is case-sensitive by default; callers may use `(?i)`. `NULL` target
  values never match.
- `CanonicalTrackLocationFilter` requires an injected
  `LocationResolverProtocol`; without one it raises
  `UnsupportedTrackFilterError`. `DeviceLocationResolver` resolves canonical
  paths through configured devices and `to_locations`.
- `RelativeTrackLocationFilter` is a component-wise suffix match gated by the
  stored platform: Windows uses the folded key, POSIX the raw key. It does not
  distinguish slots or roots and may match several locations; an empty relative
  path is unsupported.
- Filters are ANDed; sort directives apply in order, then a stable tie-break:
  tracks by `track_id ASC`, playlists by `device_id`, `location_key`,
  `playlist_id`. `LimitTrackFilter` applies after sorting.
  `include_deleted=False` adds `is_deleted = false`.

### UnitOfWork

`SqlUnitOfWork` owns one `AsyncSession` with `expire_on_commit=False` and
`autoflush=False`. Repositories never commit. `commit()` is explicit; a commit
failure rolls back and raises `DatabaseTransactionError`. Exiting without a
commit, with an exception, or with cancellation rolls back. Cleanup errors do
not suppress the original error or cancellation. `find` uses
`populate_existing=True` and explicit `selectinload`, so returned domain objects
are detached and safe to use after the session closes. ADR-0026 adds `tasks` to
the same UoW alongside tracks/playlists through application-owned journal ports;
application does not import the SQL implementation. Task state and its event
commit atomically in short transactions, never spanning transport I/O.

### SQLite and migrations

- `Database` creates the parent directory of a file URL, uses a 30-second busy
  timeout, and enables `foreign_keys=ON`, `journal_mode=WAL` and
  `synchronous=NORMAL` on every connection.
- Alembic uses an async `env.py`, `render_as_batch=True`, `compare_type=True`
  and the same parent-directory helper. URL precedence is `-x db_url` >
  `SYNCOPE_DATABASE_URL` > `alembic.ini`.
- Constraint names come from a shared `MetaData` naming convention so batch
  migrations remain stable.
- ADR-0026 adds revision `0002` after `0001` for `task_journal` and
  `task_journal_events`. Startup checks the shipped head but never creates or
  migrates schema automatically. Explicit downgrade to `0001` removes journal
  history only; existing track/playlist tables are unchanged.

### Dependencies and typing

SQLAlchemy's async support requires the `greenlet` runtime dependency, so the
project depends on `sqlalchemy[asyncio]`. SQLAlchemy 2.1 no longer ships the
`sqlalchemy.ext.mypy.plugin`; the project relies on SQLAlchemy's inline typing
instead. Protocol compatibility is checked statically in `db/_contracts.py`.

## Consequences

**Benefits:**

- The catalog distinguishes unscanned tracks from confirmed-absent tracks and
  Windows-equivalent locations from POSIX case variants.
- Query filters, sorting and limits have one documented translation per
  repository; regex work cannot block the event loop or the writer.
- Detached query results make the UnitOfWork boundary usable by application
  services.

**Trade-offs and limitations:**

- The platform heuristic can misclassify unusual POSIX paths that start with
  `//` as Windows; this is accepted and documented.
- Relative-location search is suffix-based and slot-agnostic; precise canonical
  queries require a resolver and configured device roots.
- Regex queries materialize candidate values in memory and start one Python
  process per filter evaluation; this is intended for interactive queries, not
  hot loops.
- SQLite remains single-writer. WAL and busy timeout reduce, but do not remove,
  `database is locked` and `SQLITE_BUSY_SNAPSHOT`; UnitOfWork scopes should stay
  short.
- The task journal was deferred in the initial DB stage and is now added by
  ADR-0026 for read-only device scans. It stores bounded summaries, not scan
  entries, and supplies neither automatic retries nor mutation resumption.
  Links between identical tracks (`canonical_track_id` / duplicate groups)
  remain deferred to matching/application with a separate domain contract.
