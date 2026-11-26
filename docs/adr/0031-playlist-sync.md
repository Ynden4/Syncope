# ADR-0031: Playlist synchronization slice

**Status:** Accepted (2026-11-27)

## Context

Playlist ingestion already stores imported headers and entry positions, but the
catalog is not the source of playlist order and the sync slice must never
mutate audio. Existing `sync` handles file-tree publication only.

## Decision

1. **Bytes are authoritative.** Planning reads both current playlist files,
   seals exact size/UTC mtime/full SHA-256, parses every line with
   `resolve_playlist_entry` and resolves ordered catalog owners in chunks.
   Imported SQLite entry subsets never substitute for file bytes.
2. **Two explicit modes.** `master` mirrors the leader's ordered occurrences
   (including repeats and `#EXTINF`) to the follower; `bidirectional` keeps each
   side's order and appends only entries beyond the local count of the same
   translated identity. Deletions are never propagated.
3. **Strict M3U8 subset.** Only `#EXTM3U`, blank lines, one `#EXTINF:` per path
   and path lines are rewritten. HLS, comments and orphan/repeated tags block
   the pair instead of being discarded. Rendering is UTF-8, LF, native absolute
   paths, one header, and is verified by parse+resolve before sealing.
4. **Duplicate modes.** `off`, `report`, `remove` are configurable globally and
   per ref. Same normalized path links occurrences; different paths link only
   with equal size and fresh full SHA-256. `remove` blocks on unverified hashes;
   `report` emits nonblocking `duplicate_check_partial`.
5. **Durable sealed plans.** Canonical JSON with a 32 MiB cap, strict decoding,
   embedded plan id/digest checks and a ledger (`playlist_sync_plans`,
   `playlist_sync_steps`, audio guards, duplicates, issues) with step backups.
6. **No audio mutation.** Apply rechecks every guard and playlist fact, persists
   the original bytes as a step backup before dispatch, performs one conditional
   same-directory atomic replacement, re-reads and verifies the output, and
   stops on the first failure. Windows uses `ReplaceIfExists` with no fallback.
   Android reports `replace_unavailable` rather than copying or deleting.
7. **Automatic discovery is explicit.** Name/content scoring is pure; `--save`
   appends only eligible mutual-top proposals with a 500-bps margin. Existing
   manual/auto/disabled rows reserve their physical sides, including Android
   aliases. Dry runs never write YAML or a device.

## Consequences

- Plans are deterministic, reviewable and apply only to exact observed bytes.
- A stale plan requires a new plan; it is never replayed automatically.
- The slice is read-only on devices until a guarded publisher exists for that
  platform.
