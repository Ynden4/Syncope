# ADR-0034: Missing playlist entries and master playlist cleanup

## Status

Accepted. This record amends the create-only deletion boundary of
[ADR-0030](0030-sync-create-only.md), the playlist policy of
[ADR-0031](0031-playlist-sync.md) — specifically its "deletions are never
propagated" and no-audio-mutation rules, which remain intact for audio and
catalog tracks — and the full-sync deletion composition of
[ADR-0033](0033-full-sync.md), which gains playlist-file deletion and
create-missing completion. It relies on the exact evidence and no-inferred-
absence rules of [ADR-0020](0020-domain-safety-and-identity.md) and
[ADR-0028](0028-catalog-tag-modes-android-partial-reads.md), the guarded
replacement writer of ADR-0031 and the fail-stop execution of ADR-0033.

## Context

A playlist line may name a file that exists on neither paired device. Until now
such a line blocked the pair even when both copies were proven absent. Several
temporary files may also disappear from one copy while the other copy still
references them. Conversely, a master playlist file may disappear while a
follower copy still exists; the current plan blocks, and the stale pair and
catalog rows are left behind.

Absence must never be inferred from a partial Android listing, an unavailable
root or a failed observation. Cleanup therefore works only from exact targeted
observations inside an explicit scope of mirrored track roots. The same rule
applies to a missing master playlist: the follower file must be observed exactly
before it is removed, and the deletion must remain fail-stop.

## Decision

1. **Missing-entry modes.** `playlists.missing_entries` and
   `full_sync.missing_entries` are `off` (default), `report` or `remove`.
   Ordinary playlist sync uses the `playlists` value; `sync run` overrides it
   with the `full_sync` value. The effective mode is part of the sealed playlist
   plan fingerprint.
2. **Exact mirrored scope.** Cleanup considers only paths inside a directory
   pair whose `tracks` roots mirror each other and whose devices are the two
   selected devices. For each line the source root is found, the relative path
   is mirrored into every peer root of the same slot, and source plus all peers
   are observed with `TransportEvidenceReader.observe`. Any transport error,
   unmanaged/excluded path, ambiguous nested or multi-slot root, non-TRACKS
   root, unsafe translation or partial coverage keeps the line. Absence is never
   concluded from a device listing.
3. **Per-line decisions.** `off` keeps the current behavior. `report` records a
   non-blocking `missing_entry` issue, plans no write for that pair and surfaces
   an INFO warning in the `sync run` summary. `remove` rewrites the playlist
   through the existing guarded replace/step-backup path without the absent line;
   the rewrite still carries the sealed preconditions and the target guard, and
   needs no `--confirm-deletes`. An empty result renders exactly `#EXTM3U\n`.
   `remove` never emits a line whose only evidence is another device's listing,
   and a file that exists on any side is never treated as missing. Neither mode
   deletes audio files or catalog track rows.
4. **Projected copies and duplicates.** Future catalog COPY targets are exempt
   from the missing-entry policy because they are planned to exist. Duplicate
   detection may use the sealed `expected_size`/`expected_sha256` of a projected
   copy instead of a live read. In `remove` mode a required digest that is not
   sealed blocks as `duplicate_unverified`; in `report` mode it produces the
   non-blocking `duplicate_check_partial`. A sealed digest is never replaced by
   a heuristic.
5. **Full-sync creation of absent copies.** `sync run` selects enabled
   incomplete pairs only when `playlists.create_missing` is true. A sole valid
   source copy may be published to the absent side; the created pair link is
   persisted with compare-and-swap. If both copies are proven absent, full sync
   creates no file and reports a non-blocking `playlist_missing`; ordinary
   playlist sync keeps its blocking behavior.
6. **Missing master playlists.** `full_sync.missing_playlists` is `keep`
   (default), `report` or `delete`. Only `sync run` applies this policy; ordinary
   `playlists sync` never plans master deletion and keeps its blocking
   `playlist_missing`. Only `master` pairs with a proven absent leader are
   considered; bidirectional pairs are never deleted. `report` downgrades the
   proven absence to non-blocking information and changes nothing. `delete`
   produces a `PlaylistDeletion`:
   - when the follower copy exists, the target is the sealed follower file with
     its exact expected facts and SHA-256;
   - when both copies are proven absent, the target is the follower ref from the
     configuration and is `cleanup_only`, so execution only verifies absence.
   Any other blocking finding keeps the pair blocked. A configuration pair
   without a follower ref cannot be cleaned and stays blocking.
7. **Deletion execution.** Missing master playlists are appended to the sealed
   deletion plan (schema v2) and executed in `OMNI_DELETE` after playlist purges
   and before audio unlinks. This is the only playlist-file unlink: it uses the
   guarded unlink without a content backup, re-observes the exact file and facts,
   removes it, verifies absence and never retries an indeterminate mutation. The
   playlist line cleanup and playlist-file deletion never mutate audio files or
   catalog tracks. `cleanup_only` never removes a file that unexpectedly exists.
   Bidirectional plans may not carry playlist deletions. The pair id and expected
   pair digest are sealed with the deletion.
8. **Database and configuration cleanup.** After the sealed file steps succeed,
   the final transaction removes catalog playlist rows at the sealed follower
   location before track deletion and catalog ingestion. Android primary-storage
   aliases are one physical identity. Only after the database transaction commits
   is the pair configuration updated with compare-and-swap against the sealed
   pair digest: auto pairs are removed, manual pairs are disabled, and a changed
   or missing pair fails the run with `full_sync_playlist_config_conflict`.
   A stale pair digest blocks before any file or database mutation. A retry after
   a fail-stop plans `cleanup_only` from the still-present pair configuration.
9. **Durability and surface.** `full_sync_actions` gains the `playlist_delete`
   kind (migration `0013`). Deletion plan schema v1 remains readable and
   re-encodes byte-identically without the new field; new plans use v2. The CLI
   preview and JSON show `delete-playlist <path> pair=<id> cleanup_only=<bool>`,
   and `--confirm-deletes` is required. Terminal counters include
   `playlist_deletes_done`.

## Consequences

- Cleanup is opt-in, conservative and scope-bound; unknown or unprovable
  absence keeps the current blocking behavior.
- `report`, `remove` and `delete` never mutate files while the other modes would
  not; an empty playlist remains a valid M3U8 file.
- Removing a master playlist is one fail-stop decision that also removes its
  catalog rows and either deletes or disables its pair configuration, with
  compare-and-swap protection on both sides.
- A crash after file deletion but before the configuration update leaves the
  run failed; the next run sees the pair and plans a `cleanup_only` retry.
- The new migration is limited to the action-kind constraint; deletion plan v1
  rows remain inspectable and applyable.
