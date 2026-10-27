# ADR-0010: Synchronization Topology and File Layout

- **Status:** Accepted — amended by [ADR-0020](0020-domain-safety-and-identity.md) (resolved sync locations and stale-plan guards)
- **Date:** 2026-10-10
- **Source:** `docs/базовая концепция.txt` (RU), §5.2

## Context

Changes flow between PC and phone in either direction. One of the devices can be the leader — or they can be peers. On top of that, files on the target must be laid out somehow.

## Decision

- The topology mode is assigned in config (the `devices` section):
  - **Master: Android** — additions/removals on the phone have absolute priority, the PC adjusts to the phone state;
  - **Master: PC** — the phone mirrors the PC library;
  - **Bidirectional (peer-to-peer)** — two-way sync without a leader, with configurable library merge rules and conflict resolution.
- Implementation: policies in `application/sync/strategies`, conflict resolution in `application/sync/resolvers`, device snapshot topology in `domain/snapshots`.
- **File layout** on the target (the `file_structure` section): `flat` — everything into the root without preserving structure; `preserve_tree` — keeping relative paths; later — tag-based templating.

## Consequences

**Benefits:**

- Covers both everyday scenarios ("phone leads" / "PC leads") and the hybrid one.
- The file layout mode is independent of topology.

**Trade-offs:**

- Bidirectional is the most complex mode (conflicts, partial states) — isolated into dedicated strategies and resolvers.
- Changing topology or layout mode requires a full re-synchronization.
