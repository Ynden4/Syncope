# ADR-0029: Playlist Ingestion Slice

- **Status:** Accepted (implements the playlist ingestion slice; amends [ADR-0007](0007-baseplaylist-m3u8-paths.md), [ADR-0020](0020-domain-safety-and-identity.md), [ADR-0026](0026-application-tasks-device-slice.md), [ADR-0027](0027-music-catalog-ingestion-slice.md); implements [ADR-0004](0004-sqlite-aiosqlite-sqlalchemy2.md), [ADR-0018](0018-db-top-level-layer.md), [ADR-0024](0024-database-schema-and-query-semantics.md))
- **Date:** 2026-11-20
- **Source:** project decision; current application/DB/infra/CLI implementation

## Context

ADR-0027 populated the catalog with stable tracks and physical location
observations, but left playlist ingestion out of scope. A playlist is a file
copy on one device, not a logical list: the same path can be read from Windows
and Android with different case rules, and a partial read must never replace a
previously imported copy or fabricate track identities. The next slice must
import M3U8 files idempotently, resolve entries lexically before touching
SQLite, and keep playlist reads independent of devices.

## Decision

### Playlist identity and content

- A `Playlist` remains one file-based copy with a stable `PlaylistId`. Rescanning
  the same physical path updates that identity in place; no new identity is
  created.
- `name` is the file stem, `filename` the basename, `format` is `m3u8` and
  `relative_path` is the canonical library-relative path.
- `PlaylistEntry.position` is the saved order starting at 0, including
  repetitions. It is not the M3U8 source line number.
- Every saved entry references a catalog track by its physical
  `(device_id, path_key)`. Matching never uses mirrors, filename or tags, and
  soft-deleted tracks are skipped, never resurrected.

### M3U8 parsing

- A leading UTF-8 BOM is the only tolerated prefix. Invalid UTF-8 rejects the
  whole file; there is no replacement or legacy-encoding fallback.
- Lines are split on LF and a trailing CR is removed. Blank lines and lines
  whose first non-whitespace character is `#` are ignored. `#EXTM3U` is not
  required; comments do not change the name or tags.
- Any `#EXT-X-*` directive rejects the whole file as HLS. This slice imports
  track lists only.
- The entry limit is 50,000 and applies to candidate path lines, not comments.
  A file above the limit is skipped whole, never truncated.
- A path line preserves significant spaces, quotes and `%`/environment syntax;
  control characters in a path line reject the file. Empty files and
  comment-only files are valid empty playlists.

### Path resolution

- Windows uses `PureWindowsPath`; Android uses `PurePosixPath`. Windows path
  keys are case-folded and separator-normalized; Android paths remain
  case-sensitive.
- A Windows drive-qualified absolute path is classified before a URI scheme.
  URI, UNC and `//host` references are `unsupported_reference`. Drive-relative,
  root-relative, namespace (`\\?\`), foreign absolute and Win32-invalid names
  are `invalid_path`.
- Android rejects backslashes and Windows absolute paths as ambiguous or
  foreign; `//host` is an unsupported network reference. Standard storage
  aliases (`/sdcard`, `/storage/self/primary`, `/mnt/sdcard` and
  `/storage/emulated/legacy`) are rewritten lexically to the storage form used
  by the configured roots before containment checks; an explicit path for a
  different emulated user is never remapped.
- Relative entries resolve from the playlist directory against the deepest
  configured root owning the playlist. `.`/`..` fold lexically; climbing above
  that root is rejected even if the line returns into it. Absolute entries of
  another configured root are accepted directly but any `..` component is
  rejected.
- The final path must belong to a configured root, must not be a root directory
  and must not be excluded. The filesystem is never asked whether it exists.
- The playlist location itself must be a managed canonical path; otherwise it
  is neither read nor written.

### Discovery and reconciliation

- One `playlist_scan` takes one complete device snapshot. Snapshot entries are
  grouped by physical key; a conflict in facts or extension is one skipped
  candidate with `conflicting_observation`.
- `scanned` counts unique physical keys; `candidates` counts keys whose
  extension is enabled. Files outside `library.playlist_extensions` are
  ignored. Among enabled extensions only `.m3u8` is imported; `.m3u` and other
  enabled formats produce `unsupported_format` without a read. Disabling
  `m3u8` disables the import silently.
- Files above the fixed 4 MiB limit are diagnosed without a read. The limit and
  the 50,000-entry limit are not configuration keys.
- The first candidate is read only after the whole snapshot and the playlist
  location pass their checks. A file-level error, HLS, unsupported format,
  oversize or no resolved entries never creates or replaces a copy; the run
  continues and is partial.
- A parsed file replaces entries with only the resolved tracks. Unresolved
  lines produce bounded diagnostics and are omitted. If a non-empty file has no
  resolved entries, the previous copy is left untouched and
  `no_resolved_entries` is reported.
- A valid empty file creates an empty playlist or clears the entries of an
  existing copy.
- Each file, including a skipped file, commits its checkpoint atomically.
  Already committed files survive cancellation and later failure. Cancellation
  before a file's UoW starts does not write that candidate; a transaction that
  already started is awaited through a protected commit/rollback and only its
  committed checkpoint is published.
- `complete` requires a complete snapshot, no skipped candidates and no
  skipped entries. A partial Android enumeration remains partial even when
  every discovered file was processed. The task is `succeeded` with
  `complete=false` when the run finishes partially.

### Readers and temporary files

- Windows reads through the existing verified Win32 handle and reparse-point
  checks, never a plain `open`. Size/mtime are checked before and after the
  bounded `max_bytes + 1` read.
- Android pulls each playlist once into a private, unique run directory under
  `paths.tmp` with the `syncope-playlists-` prefix, verifies the exact local
  byte count, reads locally and removes the staging file after every file. The
  run directory is removed on close. Orphan cleanup runs only in execute mode
  and only for this prefix.
- A lost ADB transport session fails the task as `playlist_failed`; it is not a
  per-file diagnostic. A local read failure is a per-file `read_error`.

### Task journal

- `TaskKind` gains `playlist_scan` with payload version 1 for context, progress
  and summary. Payloads are decoded by `(kind, version)`; a playlist v1 payload
  is never decoded as device v1.
- Playlist tasks do not run the device-scan progress pump. Counters are
  monotonic and committed with the file checkpoint.
- `latest_for_device` remains `device_scan`, so playlist history never replaces
  the device card history.
- Migration `0005` replaces the named `task_journal` kind check and preserves
  `task_journal_events` across the SQLite parent-table rebuild. Downgrade
  removes only `playlist_scan` rows and events; imported playlists, tracks and
  older history remain.

### Read commands

- `playlists list`, `playlists show` and `playlists scan` are the only commands.
  Reads do not acquire a transport, executor lock, device registry or
  `playlist_pairs`.
- Ordering is stable `PlaylistId` ascending; pagination is keyset with an
  opaque validated cursor. The default page size is 50 and the maximum is 500.
- List queries count entries in SQL and never eager-load tracks or entries.
  Show loads only `(position, track_id)` rows.
- JSON output includes `playlist_id`, device, name, filename, format, raw and
  relative paths and track count; show adds entries. Empty arrays are `[]`.
- Invalid id, cursor or limit and an unknown playlist exit with code 2. A
  partial import exits with code 3; full success is 0.

## Consequences

Playlists can be imported idempotently from Windows and Android scans and
inspected without a device. The physical `(device_id, path_key)` identity and
the no-replace-on-failure rule make partial scans safe. Deliberately excluded:
HLS, non-M3U8 formats, references and mirrors, existence checks, automatic
repair of duplicate playlist locations, matching, synchronization, Omni-Delete,
Telegram and daemon/IPC. Real Android hardware smoke remains opt-in; fake
transports cover the pull path in ordinary CI.
