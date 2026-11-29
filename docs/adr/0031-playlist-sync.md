# ADR-0031: Playlist synchronization slice

**Status:** Accepted (2026-11-29)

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
   Android prefers `mv --no-copy -fT`; Toybox `mv -fT` is accepted only when an
   owned-scratch probe proves the source inode/dev survives at the destination,
   so a copy fallback is rejected. Otherwise Android reports
   `replace_unavailable` rather than copying or deleting.
7. **Automatic discovery is explicit.** Name/content scoring is pure; `--save`
   appends eligible mutual-top proposals with a 500-bps margin, and
   `--accept-unverified` explicitly confirms otherwise unverified name matches.
   Existing manual/auto/disabled rows reserve their physical sides, including
   Android aliases. Dry runs never write YAML or a device.
8. **Root roles bound every traversal.** Each configured root has `tracks`
   and/or `playlists`; the deepest matching root decides the role. Playlist
   matching, catalog ingestion, translated refs and sync scope use only the
   allowed track area. An explicitly empty allow set matches nothing, and a
   playlist-only root nested inside a track root is denied unless a deeper
   tracks root re-allows it. Cache fingerprints include roles, track target and
   playlist target.
9. **Plans are versioned.** Schema/algorithm v2 adds `kind` (`replace` or
   `create`), an absent-target variant, and a created-pair link snapshot.
   Replace writes still require the original digest; create writes start with
   `entries_before: 0` and carry the proof of the single existing source copy.
   V1 artifacts remain inspectable/exportable but apply rejects them as stale.
10. **Creation is proven and linked last.** With `playlists.create_missing`,
    an absent follower is recreated from a leader/peer copy; an unpaired
    playlist is synthesized only when the live listing matches the catalog and
    every discovery proposal is empty. Unresolvable entries block the whole
    create. Windows stages in the final directory and uses a no-replace rename;
    Android uses an owned probe plus same-filesystem hard-link publication
    (never `mv -n` or a copy), or reports `create_unavailable`. The durable step
    starts before mkdir/dispatch, carries no backup for create, and the pair
    link is compare-and-swap persisted only after verified publication. A lost
    link is `playlist_link_unsaved` with `published` observation plus exact
    desired paths; recovery is rescan-only, never an automatic replay.

## Consequences

- Plans are deterministic, reviewable and apply only to exact observed bytes.
- A stale plan requires a new plan; it is never replayed automatically.
- The slice is read-only on devices until a guarded publisher exists for that
  platform.
