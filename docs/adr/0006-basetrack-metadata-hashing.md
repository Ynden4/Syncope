# ADR-0006: BaseTrack — Metadata via mutagen and Triple Identification

- **Status:** Accepted — amended by [ADR-0020](0020-domain-safety-and-identity.md) (identity and hashing)
- **Date:** 2026-10-10
- **Source:** `docs/базовая концепция.txt` (RU), §2 (audio metadata), §4.1

## Context

The entire system (deduplication, matching, synchronization, search) revolves around the concept of a "track". A single abstraction with reproducible identification of the same audio file across representations (PC, phone, cache) is needed.

## Decision

`BaseTrack` — the audio track abstraction:

- **Metadata via `mutagen`:** Artist, Title, Album, AlbumArtist, Year, Track/Disk Number, Bitrate, Duration, Format (read/write ID3v1/ID3v2, Vorbis Comments, MP4, FLAC).
- **Identifier generation:**
  - **meta-hash** — from normalized `Artist + Title + Duration` strings;
  - **`fast_hash`** — an I/O hash over the first $N$ KB of the file (size comes from the `hashing` config section);
  - **full SHA256** — optional (expensive I/O, enabled via config).
- **Soft delete:** the `is_deleted` flag for synchronization queries.

## Consequences

**Benefits:**

- A single identity feeds the Match Pipeline (ADR-0009), deduplication and Omni-Delete (ADR-0011).
- `fast_hash` rejects most pairs without full file reads.

**Trade-offs:**

- String normalization for the meta-hash needs explicit rules (case, whitespace, "feat.", tag differences) — a separate source of false positives.
- `mutagen` is synchronous — calls go through `asyncio.to_thread` (ADR-0002).
