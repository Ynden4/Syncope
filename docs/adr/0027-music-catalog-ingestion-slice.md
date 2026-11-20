# ADR-0027: Music Catalog Ingestion Slice

- **Status:** Accepted (implements the catalog ingestion slice; amends [ADR-0020](0020-domain-safety-and-identity.md), [ADR-0026](0026-application-tasks-device-slice.md); implements [ADR-0004](0004-sqlite-aiosqlite-sqlalchemy2.md), [ADR-0018](0018-db-top-level-layer.md), [ADR-0024](0024-database-schema-and-query-semantics.md); amended by [ADR-0028](0028-catalog-tag-modes-android-partial-reads.md))
- **Date:** 2026-11-18
- **Source:** project decision; current application/DB/infra/CLI implementation

## Context

ADR-0026 added a read-only device scan and a durable task journal but
deliberately excluded music catalog ingestion. The next slice must turn observed
audio files into stable tracks and location observations without treating a
partial scan as deletion, creating duplicate owners of one physical path,
reassigning `TrackId` on a repeated scan, or loading large Android files into
memory.

## Decision

### Identity and observation values

- A `Track` is still one file-based version. Tags, duration and format are its
  mutable metadata; `TrackId` is stable and never reassigned.
- Size, modification time, observation time, source task and optional fast/full
  hashes belong to `TrackLocationObservation`, not to the track: copies on
  different devices can differ. `Track.observations` is an immutable tuple whose
  locations must be a subset of the known `locations`, with no duplicates.
- `FileHash` carries `algorithm`, `version`, `digest`, `hashed_bytes` and
  `prefix_bytes`. Digests produced under different policies are therefore never
  silently comparable.

### Persistence

- `track_locations` gains nullable observation-fact columns. Legacy rows stay
  NULL and are mapped as "facts unknown"; no values are synthesized.
- `(device_id, path_key)` is unique across all tracks, including soft-deleted
  tracks. A tombstone keeps its physical path and is never silently resurrected.
- Migration `0003` refuses to run when legacy rows already have multiple owners
  and lists the conflicting keys; it never guesses which track should keep a
  path. Downgrade deletes only `catalog_scan` journal rows/events, because the
  previous payload reader cannot understand them, and drops the new columns and
  constraints. `device_scan` history and track/playlist data are preserved.
- `save_tracks` preserves observation facts of retained locations instead of
  deleting and recreating them as unknown.

### Scan and reconciliation

- One `catalog_scan` takes a complete device snapshot once and keeps the full
  entry list in memory; streaming enumeration is out of scope.
- Only configured audio extensions are eligible. DSF/DFF are accepted as the DSD
  family even though the configured format is `dsd`.
- Metadata is parsed before hashing. A file with an unparsable stream produces a
  diagnostic and no track; one bad file never aborts the run. Missing tags with
  a valid audio stream are allowed.
- A physical path is looked up including soft-deleted tracks. A deleted track is
  reported as `deleted_track_observed` and left unchanged. A legacy track with
  several locations is reported as `legacy_multi_location` and is not
  overwritten. Otherwise the existing track is updated in place.
- Files with the same content but different paths are different tracks. Windows
  path keys are case-folded and separator-normalized; Android paths remain
  case-sensitive.
- Tracks and durable progress counters are committed together in batches of at
  most 100. Already committed batches survive cancellation and later failure.
  A partial snapshot never implies deletion: absence is not processed in this
  slice.
- `complete` means the snapshot was complete and no metadata/hash/file
  processing failure occurred. An Android partial enumeration remains partial
  even when every discovered file was processed.

### Metadata and hashing

- `mutagen.File` is called on a caller-provided file object; nothing is written.
- Format is detected by the mutagen class/container, not by one extension:
  MP3, FLAC, Ogg Vorbis, Opus, MP4/AAC/ALAC, WAV, AIFF, APE, DSF/DSDIFF (DSD).
- Tags are read from ID3, Vorbis comments and MP4 atoms. Multi-values are joined
  deterministically; invalid numeric tags stay `None` with a diagnostic.
- Fast hashing covers `min(size, fast_hash_bytes)`; full hashing covers the
  whole file and is optional. When the fast pass already read the whole file,
  its digest is reused for the full hash.

### Device readers and temporary files

- Windows metadata/hashing uses the existing verified Win32 handle and
  reparse-point checks; the raw path is never passed to a plain `open`, and
  size/mtime are rechecked after reading.
- Android pulls each eligible file once into a private, unique run directory
  under `paths.tmp`, verifies the local size, re-observes the source location and
  computes metadata and both hashes from the same local file.
- Pulls reserve bytes in a shared cache budget before transfer. Files above the
  per-file limit are diagnosed without a pull. The staging file is removed after
  every file and the run directory after the scan.
- Only recognizable `syncope-catalog-*` run directories are removed after owner
  acquisition. Unrelated cache/tmp content is never touched. `paths.cache` is
  not required.

### Task journal

- `TaskKind` gains `catalog_scan`. Its context/progress/summary payloads use
  version 2; all `device_scan` v1 payloads remain decodable. A task record
  rejects a payload version that does not match its kind.
- `latest_for_device` defaults to `device_scan`, so catalog tasks never replace
  the read-only device card history.
- Catalog progress counters are monotonic and committed with track batches.
  Terminal transitions still flush progress on success, failure and
  cancellation. Catalog tasks do not run the device-scan progress pump, so a
  batch commit and its counters cannot race with a stale journal write.

### Read commands

- `catalog list`, `catalog show` and `catalog search` do not acquire a
  transport, executor lock or device/pair registry.
- Ordering is stable `TrackId` ascending; pagination is keyset with an opaque
  validated cursor. The default page size is 50 and the maximum is 500.
- Search is a literal case-insensitive substring over artist, title, album and
  filename. It is not a regular expression.
- JSON output includes track metadata, location facts, hash availability,
  deleted state and the latest catalog task summary. Invalid input or an unknown
  track exits with code 2.

### Amendment 2026-11-19 (ADR-0028)

- Missing tags are now governed by `library.catalog.tag_mode`
  (`strict | normal | lenient`). `normal` is the behavior described above;
  `strict` treats a file with neither artist nor title as a metadata error, and
  `lenient` preserves bounded textual raw tags without failing on invalid
  numeric values.
- `tracks.raw_tags` (migration `0004`) stores that bounded raw-tag JSON. Raw
  tags never affect `meta_hash`, search or `TrackId`, and are cleared on
  `normal`/`strict` rescans.
- Android `library.catalog.android_metadata_mode: partial` parses metadata and
  the fast-hash prefix through a block-cached `read_slice` range reader instead
  of the full temporary pull. It ignores `max_file_bytes`/`max_cache_bytes`,
  skips the optional full hash with a diagnostic, and never falls back to a
  full pull.
- `devices.conflict_policy` now accepts `newest`, `ask` or an enabled device id;
  the unimplemented `prefer_windows`/`prefer_android` values were removed with an
  explicit configuration error.

## Consequences

The catalog can be populated idempotently from Windows and Android scans,
queried without touching a device, and inspected after partial scans. The
physical-path uniqueness invariant makes a second owner impossible instead of
leaving reconciliation ambiguity.

Deliberately excluded: inferring deletions from absence, content-based merging
of different paths, resumable per-batch checkpoints after process death,
retention policies, playlist ingestion, matching, synchronization, Omni-Delete,
Telegram, daemon/IPC, hardware verification in ordinary CI, and automatic
resolution of legacy duplicate locations. A duplicate-owner database must be
repaired explicitly before migration `0003`.

The Android pull path is covered by fake-transport tests; real Android hardware
smoke remains opt-in. Windows reader tests require the Windows filesystem
adapter and are skipped elsewhere.
