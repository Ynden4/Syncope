# ADR-0019: Naming — Plain Entity Names, `Base*` Reserved for Contracts

- **Status:** Accepted (clarifies the naming in [ADR-0003](0003-ddd-layering-base-contracts.md), [ADR-0006](0006-basetrack-metadata-hashing.md), [ADR-0007](0007-baseplaylist-m3u8-paths.md))
- **Date:** 2026-10-13
- **Source:** project decision; structure review of 2026-10-13

## Context

§4 of `docs/базовая концепция.txt` names the domain abstractions `BaseTrack`, `BasePlaylist`, `BaseDevice`. In practice the `Base` prefix was carrying two different meanings at once: a **domain entity / value** (a track, a playlist) and an **abstract contract / port** (the device transport). Mixing them makes names ambiguous: `BaseX` should always answer the question "where is the implementation?", but for a plain data entity there is nothing to implement.

The codebase settled on the split: `Track` and `Playlist` are concrete, plain-named dataclasses, while `Base*` is used only for abstract ports (`BaseDevice`). The decision to abandon `Base` for entities was not recorded anywhere.

## Decision

- **Domain entities and value objects** use plain, unprefixed names: `Track`, `TrackList`, `TrackDuration`, `Playlist`, `PlaylistFormat`, `Device`, `DeviceId`, `DeviceLocation`, `RelativePath`.
- **`Base*` is reserved for abstract contracts / ports (ABCs) only:** `BaseDevice` (implemented in `infra`), and the future `BaseSource` / `BaseDownloader` plugin contracts (ADR-0012).
- Behaviour described in [ADR-0006](0006-basetrack-metadata-hashing.md) and [ADR-0007](0007-baseplaylist-m3u8-paths.md) stays valid; only the entity **names** `BaseTrack` / `BasePlaylist` are superseded by `Track` / `Playlist`.
- The ADR filenames of 0006 / 0007 are **not** renamed, to keep existing links stable.
- `docs/базовая концепция.txt` is not edited (policy in [ADR README](README.md)); this record captures the delta.

## Consequences

**Benefits:**

- A `Base*` name now unambiguously means "implement this / swap this transport"; a plain name means "value / data".
- Entities stay lightweight (plain dataclasses), contracts stay abstract (ABCs) — no accidental conflation.

**Trade-offs:**

- ADR-0006 / ADR-0007 titles still read `BaseTrack` / `BasePlaylist`; a reader must consult this record for the name mapping.
- Future entities introduced while following the base concept should drop the `Base` prefix unless they are genuine contracts.
