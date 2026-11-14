# ADR-0025: Configuration Schema, Pair Files and Atomic Updates

- **Status:** Accepted (implements [ADR-0005](0005-yaml-config-source-of-truth.md); clarifies [ADR-0009](0009-configurable-match-pipeline.md), [ADR-0010](0010-sync-topology-file-structure.md)); clarified by [ADR-0026](0026-application-tasks-device-slice.md) (frozen read-only registry and command-specific loading)
- **Date:** 2026-11-08
- **Source:** configuration-layer implementation plan; `docs/блокнот идей.txt` §1–2, §8

## Context

ADR-0005 fixed `config/config.yaml` as the single source of truth but did not
define the concrete schema, the write protocol, the secret boundary or where
machine-specific folder layouts and playlist pairs live. Two kinds of data do
not fit the shared file:

- directory roots are machine-dependent and describe the Windows ↔ Android
  library mapping;
- playlist pairs are initially produced automatically and later edited by the
  user; mixing them into the general config would make automatic rewrites
  unsafe.

The configuration layer must therefore provide strict validation, safe
two-way editing, clear diagnostics and a stable boundary for the future
application layer.

## Decision

### Main configuration

`config/config.yaml` uses `schema_version: 1` and the sections `paths`,
`files`, `database`, `logging`, `i18n`, `telegram`, `devices`, `adb`,
`file_structure`, `hashing`, `matching`, `library`, `playlists`. Defaults live
in `syncope/config/defaults.py`; only `devices` is required.

`devices.items` is an arbitrarily long list of device descriptors
discriminated by `kind` (`windows` or `android`), so any number of devices per
kind is supported. Each descriptor has `id`, `name`, `enabled`,
`scan_workers`, `progress_interval_seconds`; Android descriptors additionally
require `serial`. `devices.master` is either a device id or `bidirectional`;
a device id selects the leading device and its kind is converted to the domain
`SyncTopology` (`windows → MASTER_PC`, `android → MASTER_ANDROID`),
`bidirectional` requires at least one enabled device of each kind.

Hashing sizes are configured in kilobytes; `fast_hash_size_kb: null` means
"hash the whole file". Converters translate sizes to bytes. Matching rules are
a discriminated union on `kind` (`tags`, `filename`, `fast_hash`,
`full_hash`); plugin rule kinds are added with their plugins.

### Pair files

`config/directory_pairs.yaml` is a hand-maintained file keyed by device id:

```yaml
schema_version: 1
targets:
  pc: 'C:\Music'
  phone: /storage/emulated/0/Music
pairs:
  - id: music
    slot: music
    paths:
      pc: 'C:\Music'
      phone: /storage/emulated/0/Music
    excluded:
      pc: ['C:\Music\Temp']
      phone: [/storage/emulated/0/Music/Temp]
```

- `pairs` has at least one record; `id` is unique; `slot` is non-empty.
- A pair has at least one entry in `paths`; a device may be omitted on one
  side.
- Several pairs may share a `slot` (mirrors of one library section).
- Equivalent paths within one device id are forbidden (`path_key`).
- `excluded` is keyed by device id; every excluded path must be inside a root
  of that device. The slot is taken from the containing root. A target must be
  one of the device roots and must not be covered by an excluded folder.
- `targets` are required for enabled devices; a disabled device may omit its
  target.
- Every device id referenced by `targets`, `paths` or `excluded` must exist in
  `devices.items`.
- `domain_devices(config, directory_pairs)` builds enabled domain `Device`
  objects: roots from all pair paths, `target_root` from `targets`,
  `excluded` from `excluded`, then runs the domain `Device` invariants.
- ADR-0026 reuses the per-device `build_domain_device` conversion for a frozen
  read-only registry, retaining disabled descriptors and per-device layout
  errors for display. Registry browsing does not create transports; scan
  validates the selected descriptor before task creation. YAML remains the
  source of truth, not a new device table in SQLite.

`config/playlist_pairs.yaml` is auto-populated by `application/playlists`:

```yaml
schema_version: 1
pairs:
  - id: road-trip
    name: Road Trip
    source: auto
    confidence: 0.97
    matched_by: name
    master: null
    enabled: true
    refs:
      pc: {playlist_id: null, path: 'C:\Music\Playlists\Road Trip.m3u8', name: Road Trip}
      phone: {playlist_id: null, path: /storage/emulated/0/Music/Playlists/Road Trip.m3u8, name: Road Trip}
```

- `pairs` may be empty; `id` is unique.
- `refs` is keyed by device id and has at least one entry; `playlist_id` is
  optional until cataloging, `path` is mandatory and absolute.
- `source: manual` requires `matched_by: manual` and `confidence: null`.
- `source: auto` requires `matched_by: name | content` and a confidence in
  `[0, 1]`.
- `master` is a device id present in `refs` or `null`. New auto pairs always
  start with `master: null`.
- One playlist path may appear at most once per device.
- `validate_playlist_pairs(config, playlist_pairs)` checks that every device id
  exists and that the path matches the device platform.

`PlaylistPairStore.merge_auto(detected)` preserves manual pairs, skips
detected pairs that intersect a manual pair on any side (manual wins), updates
existing auto pairs by id, adds new auto pairs with `master: null`, and drops
auto pairs missing from the new detected set. Stale auto pairs are removed only
when the caller supplies a complete/trusted detected set; partial scans call
`merge_auto(..., complete=False)`, which keeps existing auto pairs that are not
in `detected`. Setting `master` marks the record as `source: manual` (the UI
must do the same on any manual edit).

The algorithm that detects playlist pairs (name tolerance, content matching)
belongs to `application/playlists`; the config layer only defines the file
contract and the merge operation.

### Pydantic policy

All schemas derive from `ConfigModel` with
`ConfigDict(extra="forbid", frozen=True, validate_default=True)`. Sequences are
tuples. Global `strict=True` is not enabled because it would also affect enum
handling; explicit before-validators reject booleans for numeric fields and
reject strings such as `"4"`, so accidental type coercion is impossible.
Cross-field validators enforce unique ids/priorities, `master`/device
consistency, extension normalization, Telegram allowlists and the pair-file
invariants.

### Loading

Files are read as UTF-8 with `ruamel.yaml` in round-trip mode,
`preserve_quotes=True`, `allow_duplicate_keys=False`. A document root must be a
mapping. Pydantic errors become `ConfigValidationError` with `loc: message`
entries; pydantic `input` values are omitted so secrets cannot leak. YAML
syntax errors become `ConfigReadError` with a line/column mark. Missing files
become `ConfigNotFoundError` with a hint to copy the corresponding
`*.example.yaml`. Relative config paths are resolved against the project root
(or the explicit `base_dir`), not the process working directory.

### Writing and concurrency

`ruamel.yaml` keeps key order and comments. `update_section()` replaces only
the requested branch: missing intermediate mappings are created, pydantic
models are converted to JSON-like values, and the serialized text is parsed
and validated again before anything is written. Writing uses
`tempfile.mkstemp` in the target directory, `flush`, `fsync`, close and
`os.replace`; on failure the temporary file is removed and the original file
is untouched. Comments outside the replaced branch survive; comments inside
the replaced branch are lost.

Inside one process writes are serialized by `asyncio.Lock`. Across processes
the store compares the SHA-256 of the file with the hash saved at load time; a
mismatch raises `ConfigConflictError` without writing, and the caller must
`reload()` and retry. Subscribers are called sequentially after a successful
write; their exceptions are logged and do not roll back the file, while
`asyncio.CancelledError` propagates. There is no file watcher: manual edits are
picked up by `reload()` or a restart.

The ADR-0026 CLI takes one frozen runtime snapshot at startup and does not call
`reload()` during a scan. History skips directory/playlist pair files and
transport construction, while registry/scan commands use directory pairs only.
Command independence from unrelated main-config/secret validation remains an
acceptance item recorded in ADR-0026; config-store write/subscriber APIs do not
imply CLI CRUD or hot reload.

### Secrets and environment

Secrets live only in `.env` and the process environment (environment wins).
`python-dotenv` reads the file; `Secrets` masks values in `repr` and
`validate_secrets` reports only the missing variable name. `config.yaml` and
the pair files contain no secrets.

Environment overrides are applied to a runtime copy and never rewrite files:

- `SYNCOPE_CONFIG`, `SYNCOPE_DIRECTORY_PAIRS`, `SYNCOPE_PLAYLIST_PAIRS` select
  file locations;
- `SYNCOPE_DATABASE_URL` overrides `database.url`;
- `SYNCOPE_ANDROID_SERIAL` overrides the serial of the single enabled Android
  device; zero or several enabled Android devices are an error.

### Paths and SQLite

Relative `paths.*` and `files.*` values are resolved from the project base
directory; `~` is expanded; absolute paths are kept. `database.url` is parsed
with SQLAlchemy `make_url` without importing `syncope.db`. A relative SQLite
database path is resolved from the base directory; `:memory:` and `file:` URLs
are left untouched, as are non-SQLite URLs. `database.busy_timeout_seconds` and
`database.echo` are passed to `Database`; this is the only change outside the
config layer.

### Files and examples

The working files `config/config.yaml`, `config/directory_pairs.yaml` and
`config/playlist_pairs.yaml` are gitignored. The committed
`config/*.example.yaml` files are valid as shipped (`telegram.enabled: false`,
empty allowlist), so tests and first-run loading do not require secrets or
working files. `.env.example` lists secret names without values.

## Consequences

**Benefits:**

- One strict schema per file with readable diagnostics and no silent typos.
- Programmatic edits touch only the affected branch and cannot corrupt the
  file on failure.
- Machine-specific directory mappings and auto-generated playlist pairs stay
  out of the general config and can evolve independently.
- Manual playlist edits are never overwritten by automatic matching.

**Trade-offs and limitations:**

- Comments inside a replaced branch are lost; only comments outside survive.
- Manual file edits are not watched; `reload()` or a restart is required.
- Device lists are supported, but the domain topology is still kind-based:
  a device-id master maps to its platform's topology, so per-device topologies
  remain a future domain change.
- Directory pairs are manual; automatic directory pairing is not planned.
- Plugin/report configuration and file-structure templates remain deferred;
  `extra="forbid"` rejects unsupported sections. The task journal now lives in
  SQLite under ADR-0026 and does not add a YAML configuration section.
- `merge_auto` removes stale auto pairs only for a complete detected set;
  partial scans must pass `complete=False`, otherwise temporarily missing
  playlists could look removed.
- SQLite and relative paths use the configured/inferred stable base directory,
  not arbitrary process cwd. ADR-0026 bootstrap reuses these rules; SQLite
  `file:` URI executor ownership remains a separate limitation of that slice.
- `python-dotenv` is a new runtime dependency.
