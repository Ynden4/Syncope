# ADR-0030: Frozen sync scope, sealed plans and create-only apply

## Status

Accepted for the first synchronization slice.

## Context

The earlier synchronization prototype planned from two whole-device snapshots
and could derive deletions from an incomplete Android library scan. ADB `LIST`
ends with `DONE` even when `opendir`/`readdir` failed, so a partial scan must
never be treated as proof of absence. Mirror roots, Windows case-insensitivity,
flat layouts and concurrent tasks add further ambiguity. A durable dry plan must
be reproducible, inspectable and safe to apply after a process restart.

## Decision

1. **Freeze the request scope before I/O.** `sync plan` accepts either one slot,
   one directory pair or all configured slots. `--pair` selects exactly the two
   physical roots of that pair; it never expands to every mirror of the slot.
   Target roots come from `Device.target_root`, then the only configured root of
   that slot; YAML ordering never chooses a target.
2. **Evidence, not inference.** Absence is accepted only from a complete exact
   `LOCATIONS` observation, or from the bounded Android flat proof for flat
   layouts. A positive targeted observation is merged into the inventory. A
   permission error, timeout, symlink, malformed listing or missing coverage is
   an explicit issue or conflict, never absence.
3. **Sealed plans.** A dry plan is persisted as canonical schema-v1 JSON with a
   `plan_id`, algorithm version, scope, config/left/right fingerprints and a
   plan digest. The repository stores the exact bytes, verifies the digest and
   refuses legacy mutable plans. `sync apply` accepts only a stored `plan_id`.
4. **Local conflicts block only their component.** Conflicted paths and their
   physical evidence reserve copy sources and targets; unrelated actions remain
   in the plan. Conflicts and report-only deletion previews are never global
   blockers.
5. **Create-only apply.** The executor performs one full read-only precheck,
   then moves each action through `pending -> running -> done|failed|uncertain`
   with compare-and-set transitions. It never overwrites, never retries and
   never deletes. A failed or uncertain step leaves later steps pending and
   requires a new plan.
6. **Durable ownership.** A planning task, its sealed artifact and its terminal
   journal state commit in one transaction. Apply claims the plan with a
   conditional `apply_task_id IS NULL` update in the same transaction that
   creates the pending apply task. Recovery marks running steps `uncertain` in
   the same transaction that interrupts the task.
7. **Honest reporting.** `delete_previews` are printed as
   `would delete ... (not executed)`. `complete` means the supported result was
   achieved without warnings; it is not merely task success.

## Consequences

- Android masters can plan without a complete library cache, but only the
  bounded flat proof can justify flat-layout deletion previews.
- A configuration, root, serial/endpoint or layout change invalidates a stored
  plan before its first mutation.
- Conflicts are actionable and local; users can replan the affected component
  without losing independent copy work.
- The wire schema and step ledger are stable extension points for a future
  confirmed delete slice.
