# ADR-0032: Explicit deletion, OmniDelete and versioned sync DELETE

## Status

Accepted. This record defines a separate executable deletion mode. It amends the
start and completion rules of [ADR-0011](0011-omni-delete.md) and
[ADR-0020](0020-domain-safety-and-identity.md), and extends the create-only
sealed plan of [ADR-0030](0030-sync-create-only.md) with a versioned DELETE mode.
Those historical decisions remain valid outside the parts superseded here.

## Context

ADR-0011 described an Omni-Delete that started with a soft delete and retried
individual steps from the task journal. The current catalog uses hard
availability semantics, physical `(device_id, path_key)` identity and immutable
locations per `TrackId`. Keeping the old `DeletionPlan.for_track` contract as an
executable path would create a second, incompatible deletion behaviour.

Deletion also needs explicit scope. A file may exist on several devices, some
locations may be outside managed roots, playlist files may be stale, and some
`.m3u8` lines may use constructs that cannot be preserved by a rewrite. The
operation must never infer consent from a dry plan alone and must never extend
its target set during recovery.

Audio synchronization is currently a tracks sync: a sealed COPY plan with a
report-only delete preview. Future full synchronization will compose tracks
sync, playlist sync and OmniDelete; that composition is not part of this
decision.

## Decision

1. **OmniDelete is a hard delete.** The selected `TrackId` and its accepted
   matching copies are removed from the catalog and their managed audio files
   are physically unlinked. Matching is configured by
   `deletion.omni.matched_copies`:
   `off` (selected track only), `accepted` (all accepted matches) or `sha256`
   (accepted matches with the same complete SHA-256; the default). The
   catalogized audio and live managed `.m3u8` files define the claimed scope
   "everywhere"; external locations are kept with an explicit warning.
2. **Deletion is a sealed, resumable plan.** A direct command stores an
   immutable `DeletionArtifact` in its own journal
   (`deletion_plans`/`deletion_steps`), with device, matching and deletion
   fingerprints. `apply` requires `--confirm`; `resume` continues the same
   sealed plan and never adds targets. `inspect` reads the journal without a
   lock; `inspect --observe` takes the executor lock and records observations of
   uncertain steps without changing their state.
3. **Ordering is fixed.** Playlist rewrites run first, then audio unlinks, then
   one final catalog transaction. A failure leaves later steps pending and
   requires an explicit resume. Unconfirmed effects become `uncertain`, never
   success. `expected=None` means a confirmed absence at plan time and produces a
   verify-absence no-op instead of a `remove` call.
4. **Deletion configuration is explicit.** The global `deletion` section owns
   OmniDelete only. `deletion.playlists.purge` (default `true`) controls `.m3u8`
   rewrites; `false` still removes `playlist_entries`, otherwise the hard delete
   would violate the foreign key. `deletion.playlists.unsupported` is `block`
   (default) or `preserve`. CLI overrides apply to one plan and are part of the
   deletion fingerprint. `playlists.auto_purge_on_delete` stays a deprecated
   alias of `deletion.playlists.purge`.
5. **Matching is not rescanned.** Matching uses the current catalog and the
   matching service without hidden rescans. `deletion.omni.matching_min_score`
   can only tighten `matching.accept_score`. In `sha256` mode a missing complete
   digest is a warning and the copy is not deleted; this slice never computes a
   missing full digest just to authorize deletion. Ambiguous matches block the
   whole plan.
6. **Device-only and DB-only operations are separate.** Device-only removes one
   exact audio file and managed playlist references on one device; catalog rows
   and playlist rows stay. DB-only physically removes the selected catalog row
   (and its playlist positions), never a file. Removing a playlist row keeps its
   external `.m3u8` file and configured links.
7. **Playlist rewrites preserve bytes.** The purge works on raw bytes, strict
   UTF-8 with an optional BOM, LF line endings and physical `path_key` identity.
   Block mode validates the full renderable grammar and every resolvable entry;
   preserve mode removes exact path lines and their associated `#EXTINF` and
   keeps every other byte. A rewrite uses the existing guarded atomic playlist
   publisher and is verified by an independent read.
8. **Sync gains a versioned DELETE mode.** The existing schema 1 / algorithm 2
   wire format and output stay unchanged and remain COPY-only. Opt-in
   `--include-deletes` creates schema 2 / algorithm 3 with a required
   `delete_actions` tuple; the existing `sync_steps` ledger indexes COPY first
   and DELETE from `len(actions)`. Only preview candidates that are fresh,
   proven and not advanced are promoted. Apply requires `--confirm-deletes`
   before the claim, a matching apply task id at execution, exact absent-target
   proof before each unlink, and the existing fail-stop uncertainty rules. Sync
   never edits the catalog or `.m3u8` files.
9. **Legacy contracts are deprecated, not executable.** `DeletionPlan.for_track`
   and `TrackDeleterProtocol` remain for historical import compatibility but are
   marked deprecated. `is_deleted`/`remove_tracks` keep their existing soft-delete
   meaning and are not reused by this slice.
10. **Composition boundary.** Current tracks sync (`SyncExecutor` /
    `FrozenSyncPlan`) and OmniDelete (`DeletionService` / `DeletionArtifact`)
    remain independent application services. A future `FullSyncOrchestrator`
    owns sub-plan ordering, cross-plan overlap, a shared snapshot and task
    progress; it calls public application methods rather than the CLI. This slice
    adds no `FullSyncPlan`, no shared journal and no dependency between
    `SyncExecutor` and `DeletionService`.

## Consequences

- Deleting is not a soft mark: the row, its locations and its playlist
  positions are removed in one transaction after device steps succeed.
- A file saved again after OmniDelete can be imported as a new `TrackId`; this
  is intended.
- Offline devices, incomplete scans, unsupported playlist lines and changed
  facts block or invalidate the plan instead of being guessed.
- `allow_offline_playlists` is a plan-time CLI decision, sealed into the
  artifact, and an incomplete playlist scope is reported explicitly.
- The tracks sync remains a tracks-only operation; playlist sync and future full
  sync are separate application-level compositions.
