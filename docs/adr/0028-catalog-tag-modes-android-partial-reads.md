# ADR-0028: Catalog Tag Modes, Android Partial Reads and Device Conflict Policy

- **Status:** Accepted (amends [ADR-0027](0027-music-catalog-ingestion-slice.md); clarifies [ADR-0025](0025-config-schema-and-atomic-updates.md))
- **Date:** 2026-11-19
- **Source:** project decision; catalog tag-mode and Android partial-read implementation

## Context

ADR-0027 cataloged a file only after pulling it whole on Android and treated
missing tags as a valid observation. Two gaps followed: a large Android library
paid a full transfer for metadata that lives near the start of the container,
and tag policy was global only by accident. The configuration also carried
`prefer_windows` / `prefer_android` conflict values that were never implemented
and could silently be mistaken for working behavior.

This slice adds three configurable behaviors without changing track identity:
metadata tag strictness, a bounded Android range reader, and a validated
conflict policy selector. BOM normalization and ID3 frame unwrapping from
ADR-0027 stay in place.

## Decision

### Configuration

`library.catalog` gains:

```yaml
library:
  catalog:
    tag_mode: normal              # strict | normal | lenient
    android_metadata_mode: full   # full | partial
    android_metadata_max_bytes: 8388608
    android_metadata_chunk_bytes: 131072
```

- Defaults preserve the ADR-0027 behavior: `tag_mode: normal`,
  `android_metadata_mode: full`.
- `android_metadata_chunk_bytes` must be between 64 KiB and 256 KiB and must not
  exceed `android_metadata_max_bytes`.
- `android_metadata_mode: partial` requires a finite `hashing.fast_hash_size_kb`.
  A `null` whole-file fast hash is rejected because partial mode must never need
  the whole file.
- `hashing.full_hash_enabled: true` remains allowed in partial mode; the full
  hash is skipped and diagnosed per file.
- `max_file_bytes` and `max_cache_bytes` apply only to the full-pull Android
  reader. Partial mode uses `android_metadata_max_bytes` as its only read bound.
- Tag and Android modes are global; per-device overrides are out of scope.

`devices.conflict_policy` accepts `newest`, `ask`, or an enabled configured
device id:

```yaml
devices:
  master: pc
  conflict_policy: pc
```

- `ConflictPolicy` keeps only `newest` and `ask`. `prefer_windows` and
  `prefer_android` are removed with an explicit error:
  `conflict_policy prefer_windows was removed; use a configured device id`.
- The field is a non-empty string validated in `DevicesConfig`; an unknown,
  disabled or keyword-like value is rejected.
- `conflict_device_id(config)` converts the selector to a `DeviceId` or `None`
  for keyword policies. No sync conflict-resolution behavior is added here.

### Tag modes

A new `TagMode` is passed to `parse_metadata`:

- `strict`: after parsing, a file with neither artist nor title returns
  `MetadataStatus.MISSING_TAGS` with no `AudioMetadata`. The service counts it
  as a metadata error, skips the file and marks the task partial. Invalid
  `TRCK`/`TPOS` still produce `invalid_tag` when the track is cataloged.
- `normal`: ADR-0027 behavior. Missing tags are allowed; invalid numeric tags
  produce `invalid_tag` and typed fields stay `NULL`.
- `lenient`: all textual raw tags are collected into bounded `TrackTags.raw_tags`;
  invalid typed values stay `NULL` but are preserved in `raw_tags` and do not
  produce `invalid_tag`.

`TrackTags.raw_tags` is a tuple of `(key, values)` pairs bounded to 64 tags,
16 values per tag, 512 characters per value and 16 KiB of JSON. Binary or
oversized frames are skipped and produce one non-fatal `raw_tags_truncated`
diagnostic. Raw tags do not participate in `meta_hash`, search or `TrackId`.

### Persistence

Migration `0004` adds nullable `tracks.raw_tags` (JSON text). Legacy `NULL`
maps to an empty tuple. In `normal` and `strict` scans the column is written as
`NULL`, so a mode switch cannot leave stale raw values behind. Malformed JSON
or values outside the bounds raise `DatabaseMappingError`. `catalog show`
prints raw tags compactly and JSON output includes
`raw_tags: {KEY: [values]}`.

### Android partial reader

`CatalogPolicy` gains `tag_mode` and an `AndroidCatalogPolicy`
(`metadata_mode`, `metadata_max_bytes`, `metadata_chunk_bytes`). Bootstrap
selects a reader by platform and mode:

- Windows: the existing verified handle reader with `tag_mode`.
- Android `full`: the existing single temporary pull with `tag_mode`.
- Android `partial`: a new `AndroidSliceCatalogFileReader`.

The partial reader wraps `BaseDevice.read_slice` in a block-cached, seekable
file-like object consumed synchronously by mutagen from a worker thread. The
async transport call is scheduled on the owning loop with
`asyncio.run_coroutine_threadsafe`; one-block lookahead prefetch keeps
sequential container parsing cheap. All fetched metadata bytes share the
`android_metadata_max_bytes` budget. There is no full pull, no temporary file
and no `paths.tmp`/cache reservation.

`open_session` verifies the source with `take_snapshot_for([location])` before
yielding and again after a successful session; a size/mtime change raises
`CatalogSourceChangedError`. `metadata()` parses the range file with `tag_mode`.
`hashes()` reads only `min(size, fast_hash_bytes)` and reuses cached blocks;
with `full_hash_enabled` it returns no full hash and a `full_hash_skipped`
diagnostic. A budget overrun becomes a per-file `partial_read_limit` error and
an unsupported `read_slice`/`dd` becomes `partial_read_unsupported`; both skip
the file with a diagnostic. Transport-session loss still fails the task.
`max_file_bytes` is ignored in partial mode and there is no silent fallback to
a full pull.

### Task payload

`CatalogTaskContext` gains `tag_mode`, `android_metadata_mode` and
`android_metadata_max_bytes`. Catalog payloads stay version 2; rows written
before this slice decode with `normal`, `full` and an 8 MiB budget. The service
context includes the same effective values. Scan outcome counters are unchanged:
raw-tag truncation and skipped full hashes are diagnostics, not failures.

## Consequences

Android catalog scans can parse metadata without transferring whole files, and
large files are limited only by the metadata budget. Operators can choose how
strictly missing tags are treated and preserve raw textual tags without letting
them affect identity. `conflict_policy` becomes a validated selector that can be
consumed by a future sync slice instead of an unimplemented enum value.

Deliberately excluded: guaranteed metadata parity for every container in
partial mode, fallback from partial to full pull, Android hardware tests in
ordinary CI, per-device tag/Android mode overrides, actual sync conflict
resolution, search over raw tags, binary tag storage and raw-tag editing.
