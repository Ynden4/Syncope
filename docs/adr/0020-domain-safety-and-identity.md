# ADR-0020: Domain Identity, Path Safety and Explicit Operation Coverage

- **Status:** Accepted (amends 0006–0011 and clarifies 0018; amended 2026-11-03, 2026-11-18); implementation boundaries clarified by [ADR-0026](0026-application-tasks-device-slice.md), catalog identity amended by [ADR-0027](0027-music-catalog-ingestion-slice.md)
- **Date:** 2026-10-22

## Context

The initial domain review found platform-dependent canonical paths, unsafe path
joins, mutable metadata-derived identities and insufficient operation coverage.
These contracts must be corrected before persistence and file executors exist.

## Decision

- `TrackId` is an opaque generated identifier, restored by persistence and not
  reassigned on an entity. `TrackMetaHash` is a non-unique candidate lookup hint,
  SHA-256 over a JSON array of normalized artist/title/whole-second duration.
  Missing tags and different recordings can share this hint. It is not a unique
  database constraint. Editing metadata never changes the entity ID.
- Track equality uses stable identity. `TrackList` represents ordered entries
  and allows repetitions for playlists; append/extend are linear. Catalog
  repositories enforce uniqueness by ID, not metadata or mutable presence.
- Relative paths are normalized to POSIX components, case-preserving, without
  anchors, drives, parent traversal, ambiguous backslashes or control characters.
  Different slots are distinct. Windows destinations reject reserved/invalid
  names instead of silently renaming. Windows case-only collisions must be
  resolved as explicit conflicts before execution; Android remains case-sensitive.
- Device layouts require absolute traversal-free roots. Equivalent roots cannot
  be repeated across slots. An excluded ancestor cannot cover the target root.
  Nested roots remain legal; longest-root resolution applies.
- Lexical validation is not a filesystem security boundary. File adapters must
  enforce resolved containment, reject symlinks/junctions and guard against
  replacement races at execution. Physical transports are implemented under
  ADR-0022/0023, with their documented platform/race limitations; the read-only
  ADR-0026 slice does not strengthen their mutation guarantees.
- Snapshots record platform, explicit roots/requested locations, exclusions and
  completeness (false by default). Comparison requires complete, equal coverage.
  Missing requested files remain in LOCATIONS scope. Duplicate platform-equivalent
  paths and entries outside coverage are rejected. Scan errors must not be
  represented as successful absence observations.
- Sync actions contain a canonical slot/path plus resolved source/destination
  locations. COPY checks observed source size/mtime and creates the destination
  exclusively; DELETE verifies observed target size/mtime. These are stale-plan
  guards, not content authentication: a content hash is needed for stronger
  identity guarantees. Unresolved conflicts and duplicate targets block execution.
- Omni-Delete stores stable track ID and fixed targets, not a mutable Track.
  The caller must supply the complete playlist/managed-device scope independently
  of physical presence. Only per-step status/error are mutable for journaling.
- Matching categories accept plugin strings; unique configured `rule_id` is
  separate from category. Raw scores are finite in [0, 1]; application weights
  are applied later. Several independently configured rules may share a category.
- Validated queries own immutable criterion sequences. Predicates are ANDed,
  sorts apply in listed order, then a single limit applies. Duplicate sort fields,
  duplicate limits and unknown criteria fail. Track ID/location break sort ties.
  Deleted tracks are excluded by default. Regex uses Python syntax, bounded
  pattern length and syntax validation; adapters must enforce an execution deadline
  in an isolated worker. Syntax validation alone does not prevent ReDoS.
- Repository mutations share a caller-owned UnitOfWork and never commit alone.
  Track removal is idempotent soft deletion. Persist task intent atomically before
  external I/O. Concrete persistence/UoW is implemented under ADR-0024; ADR-0026
  adds scan task intent/state/events before transport I/O. Mutation journaling
  and resumable execution remain future work, not guarantees of these protocols
  or of the read-only task journal.
- Runtime uses the locked SQLAlchemy 2.1.4 dependency; references to 2.0 describe
  the original API baseline, not the currently installed version.

## Amendment 2026-11-03 (pre-database correctness)

- A `Track` is one file-based version, not a logical recording. Different
  formats are different entities with different `TrackId` values; matching
  returns candidates and never merges identities or writes candidates into
  `locations`. `filename` is the primary version name; a copy's basename lives
  in its `DeviceLocation`. `locations=None` (not scanned) and an empty
  frozenset (confirmed absent) are distinct and persistence must preserve the
  difference. Size and mtime are observations, not content hashes.
- `TrackInPlaylistFilter` carries a non-empty immutable tuple of `PlaylistId`.
  Membership is by stable identity, not by name; same-named playlists on
  different devices are distinct. Several membership filters are ANDed.
- `DeletionStepRecord.expected` is an immutable observed `FilePrecondition`,
  mandatory for `DELETE_FILE` and forbidden for other steps. `for_track`
  requires preconditions for every known location and device descriptors for
  platform-aware keys; a missing, conflicting or unknown-device condition is a
  domain error. Windows-equivalent locations are deduplicated by
  `(DeviceId, path_key)` with a deterministic spelling. A manually restored plan
  is validated for one leading database mark, step/target types and duplicate
  targets.
- `SyncPlan.validate_for_execution` checks source lifetime by platform-normalized
  keys: a DELETE of a path read by a later COPY is refused; COPY followed by
  DELETE is allowed only under sequential fail-stop execution. A COPY may not
  read a path created by another action of the same plan, because preconditions
  describe the observation before execution. DELETE `action.path` must match its
  target and COPY `action.path` must match its source; a FLAT target may change
  the relative path but not the slot.
- `MatchReport` normalizes its sequences to tuples, rejects duplicate unmatched
  IDs and an unmatched track that also has a candidate match. Many-to-many
  candidates remain legal. `TrackMatch.evidence` is normalized to a tuple.
- Playlist repository updates use the stable `PlaylistId`; `location` is a
  separate unique physical key, not entity identity. `remove_playlists` accepts
  IDs, ignores missing IDs and processes repeated IDs once.

## Amendment 2026-11-18 (catalog observations)

- File size, modification time, observation time, source task and optional
  fast/full content hashes belong to `TrackLocationObservation`, not to the
  track. A track's observations must reference its known locations without
  duplicates; an unscanned track cannot carry observations.
- `FileHash` stores the algorithm, version, digest, actually hashed byte count
  and configured prefix, so digests from different policies are not compared as
  if they were identical.
- One physical `(device_id, path_key)` has exactly one owning track, including
  when that track is soft-deleted. Catalog ingestion reconciles by this key and
  never creates a second owner; legacy multi-location tracks are reported, not
  silently rewritten.
- Windows keys remain case-folded and separator-normalized; Android keys remain
  case-sensitive. The same lexical key function is used by persistence and by
  catalog reconciliation.

## Consequences

At the original domain change these breaking APIs needed no database migration;
persistence now exists under ADR-0024/0026. Callers must pass playlist scope,
snapshot coverage and file preconditions explicitly. Tests cover regressions and
CI runs lint/format/type/test checks on Windows and Linux. Hardware, filesystem
race protection, regex deadlines and transaction atomicity require integration
tests when their adapters are implemented; the domain tests do not prove them.
