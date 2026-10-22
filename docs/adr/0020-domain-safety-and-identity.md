# ADR-0020: Domain Identity, Path Safety and Explicit Operation Coverage

- **Status:** Accepted (amends 0006–0011 and clarifies 0018)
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
  replacement races at execution. No current adapter implements physical I/O.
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
  external I/O. Concrete repositories, transaction handling and task journal are
  future implementation work, not guarantees supplied by these protocols alone.
- Runtime uses the locked SQLAlchemy 2.1.4 dependency; references to 2.0 describe
  the original API baseline, not the currently installed version.

## Consequences

These intentionally breaking domain API changes need no database migration yet:
there are no implemented persistence models. Callers must pass playlist scope,
snapshot coverage and file preconditions explicitly. Tests cover regressions and
CI runs lint/format/type/test checks on Windows and Linux. Hardware, filesystem
race protection, regex deadlines and transaction atomicity require integration
tests when their adapters are implemented; the domain tests do not prove them.
