# ADR-0007: BasePlaylist — .m3u8 Format and Path Normalization

- **Status:** Accepted — amended by [ADR-0020](0020-domain-safety-and-identity.md) (path safety)
- **Date:** 2026-10-10
- **Source:** `docs/базовая концепция.txt` (RU), §4.2

## Context

Playlists are stored as `.m3u8` files on both devices, and the paths inside them fundamentally differ: Windows (`\`, drive letters) versus Android (`/`, `/storage/emulated/0/...`). Without a normalization layer, playlists are not portable.

## Decision

`BasePlaylist` — the playlist abstraction:

- Storage format — **`.m3u8` (UTF-8)**.
- **Path normalization:** a mechanism to adapt paths between Windows and Android; root path mapping (drive letter ↔ mount point) lives in the `devices` config section (ADR-0005), the domain logic lives in `domain/paths`.
- **Library mapping:** tracks inside a playlist are identified by a configurable algorithm (the same rules as the Match Pipeline, ADR-0009).
- On Omni-Delete, the track is purged from local `.m3u8` playlists on both devices (ADR-0011).

## Consequences

**Benefits:**

- Playlists survive device changes and library migrations.
- A single point of truth for paths — the config, not hardcoded mappings.

**Trade-offs:**

- Non-standard Android storage layouts require manual root path configuration.
- The `.m3u8` format is poor (paths only) — metadata comes from the library.
