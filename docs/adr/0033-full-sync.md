# ADR-0033: Full sync composition

## Status

Accepted. This record supersedes the composition boundary of
[ADR-0032](0032-explicit-deletion.md) that deferred full synchronization. It
composes the sealed tracks plan of [ADR-0030](0030-sync-create-only.md), the
playlist plan of [ADR-0031](0031-playlist-sync.md) and the OmniDelete semantics
of [ADR-0011](0011-omni-delete.md) / [ADR-0032](0032-explicit-deletion.md) into
one preplanned operation. It relies on the topology and file layout of
[ADR-0010](0010-sync-topology-file-structure.md), the physical identity and
safety rules of [ADR-0020](0020-domain-safety-and-identity.md), and the durable
task journal of [ADR-0026](0026-application-tasks-device-slice.md).

## Context

The existing tracks sync is create-only by default and treats delete previews
as report-only. Playlist sync is a separate sealed plan. OmniDelete is a direct
track deletion with its own artifact. Users need one command that plans the
whole copy/playlist/delete composition, shows its destructive targets, and then
executes it fail-stop without creating a second task per subplan.

Planning must read the same catalog snapshots for copies and deletions, must not
infer deletion from absent playlist lines, and must prove every unlink from the
exact snapshots. A playlist may refer to a track that will be copied later in
the same run, and a playlist cleanup line may refer to a file that will be
unlinked; both cases must be planned without a live target file or premature
catalog writes. Configuration changes between planning and apply, or changes in
the live world, must abort before the next phase instead of being guessed.

## Decision

1. **Command surface.** The former file `sync` becomes
   `catalog sync plan|apply|inspect`. Full synchronization is a single
   `sync run --left-device ID --right-device ID [--slot SLOT | --pair PAIR]
   [--playlist-pair PAIR_ID] [--scope-policy device|catalog_scope]
   [--confirm-deletes] [--json]`. There is no `sync plan`, no separate
   full-sync apply command and no automatic resume of a partial run.
2. **Preplan under reservation.** `sync run` reserves both devices, validates
   topology and scope, performs a read-only two-stage plan and inspects the
   sealed `FullSyncDeletionPlan`. If it contains unlinks, playlist purges or
   catalog deletes and `--confirm-deletes` is absent, the command releases the
   reservation and exits `EXIT_INVALID` before a task row or any mutation exists.
   A plan without deletion targets may run without the flag.
3. **Two-stage planning.** Stage one runs the catalog planner once and keeps the
   exact left/right snapshots (`CatalogPlanEvidence`). Stage two derives
   provisional deletion candidates from exact delete previews and catalog
   ownership, builds playlist writes with deletion-line suppression and
   future-copy projection, then seals playlist purges from current playlist
   bytes. `FullSyncPlan` itself is not serialized: catalog and playlist subplans
   live in their existing plan/step ledgers, the immutable deletion artifact and
   action ledger live in the full-sync run ledger. Android directory listing is
   partial by protocol (ADR-0028), so full sync accepts a blocker-free,
   conflict-free catalog plan even when `observations_complete` is false; COPY
   sources still use exact file facts and destructive previews still require the
   exact target/absence proofs, and    partial enumeration is never promoted to
   absence. A playlist may already name a future COPY target that does not exist
   yet; reads accept that line only when it matches a sealed projected COPY
   target, without a catalog owner or live file.
4. **One durable task.** On confirmation exactly one `full_sync` task is
   created. In one transaction the run stores/claims both subplans, inserts the
   run row and mirrors every catalog COPY, playlist write, audio unlink,
   playlist purge, catalog ingest, catalog delete and database commit into
   `full_sync_actions`. Claims are exclusive: ordinary `catalog sync` and
   `playlists sync` commands cannot consume the subplans. The reservation is
   released only by terminal task cleanup.
5. **Ordered fail-stop execution.** A single `FullSyncOrchestrator` runs
   catalog COPY actions, playlist writes, OmniDelete files/purges and the final
   database transaction. Every action is `PENDING` before dispatch, `RUNNING`
   immediately before dispatch, and `DONE` only after its effect is proven; a
   running row becomes `UNCERTAIN` on recovery. A failed, uncertain, incomplete
   or cancelled phase leaves later phase rows `PENDING` and starts no later
   mutation. Recovery marks the task interrupted and never resumes or replans.
6. **Target ingestion.** The final transaction re-observes every DONE COPY
   target, re-reads external playlist references and only then attaches the
   target `DeviceLocation` to the existing source `TrackId`; the same owner is
   idempotent, a different owner rejects the transaction. Full sync never
   imports `playlist_entries` from written playlist files. Catalog rows for
   proven last-copy deletions are removed in the same transaction, which also
   compacts existing playlist positions. Catalog scans are additive, so a
   target path can still be owned by a stale track whose only known location is
   that absent target; full sync reconciles such a single-location owner by
   reassigning its playlist references to the copied source `TrackId`, deleting
   the stale row and ingesting the target before commit. A stale owner with any
   other known location, or with an unprovable target, remains a blocking
   conflict.
7. **Deletion scope.** A master plan unlinks exact pair-scoped preview files and
   deletes a row only when no known location remains. `full_sync.scope_policy`
   is `device` (default) or `catalog_scope`; `device` preserves rows with a copy
   outside the pair/scope and warns, while `catalog_scope` skips the whole
   candidate if any known location is outside the selected catalog scope. A
   zero-owner preview is an `unmanaged_orphan` warning and is never unlinked or
   suppressed; multiple owners block planning. A bidirectional plan has no
   unlinks and never deletes a row for an owned preview; it may delete only
   tracks whose known locations are proven absent. External database playlist
   references outside the selected playlist scope preserve the row.
8. **Playlist policy.** Only unchanged files of the selected playlist pair (or
   the whole set sealed by the playlist plan) are purged; files that are
   playlist write targets are excluded from purge to prevent overlap. Playlist
   cleanup lines for planned deletion targets are suppressed before catalog or
   audio resolution. Full-sync plans use playlist schema v3: a future COPY target
   may appear in a playlist plan through a projected guard sealed from the COPY
   `expected_*` facts; the writer accepts it only when the corresponding catalog
   COPY action is DONE and the target facts are independently observed, without
   a catalog owner and without a planning-time database write. Schema v2 remains
   applyable and schema v1 remains inspect-only.
9. **Migrations.** `0011_catalog_sync_rename` renames the persisted task kinds.
   `0012_full_sync` adds the `full_sync` task kind, `full_sync_runs` and
   `full_sync_actions`; no whole-plan artifact table is added.

## Consequences

- A full run is one user decision and one terminal summary; progress does not
  create apply tasks, and a partial result requires a new full plan.
- Copy planning and deletion planning share one snapshot pass, keeping local
  file I/O bounded.
- Destructive work is impossible without an explicit confirmation and a sealed
  plan; any stale fact, non-mergeable target-owner conflict or unsafe playlist rewrite blocks
  before the first mutation.
- The catalog and playlist ledgers gain full-sync claims; later ordinary
  commands cannot consume those plans, including after the full-sync task ends.
- A process loss leaves the run interrupted, with running actions uncertain and
  later actions pending. Reconciliation is a new `sync run`, not a resume.
- The old "full sync is future work" boundary in ADR-0032 is superseded by this
  decision; ADR-0032 still governs direct OmniDelete.
