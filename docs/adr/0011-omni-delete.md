# ADR-0011: Omni-Delete — Cross-cutting Track Deletion

- **Status:** Accepted — amended by [ADR-0020](0020-domain-safety-and-identity.md) (stable track id and fixed targets)
- **Date:** 2026-10-10
- **Source:** `docs/базовая концепция.txt` (RU), §5.3, §6.1

## Context

Deleting a track "in one place" leaves garbage elsewhere: the file stays on the phone, the record stays in the DB, references stay in `.m3u8` playlists. The user needs one button that guarantees a consistent ecosystem state.

## Decision

Cross-cutting deletion of a track across the whole ecosystem ("Delete everywhere"):

1. Initiated via the manager UI: search → track card → confirmation (ADR-0001).
2. Mark the DB record: `is_deleted = True` (soft delete, ADR-0004).
3. Delete the physical file on the Windows disk.
4. Delete the physical file on Android via ADB (ADR-0008).
5. Automatically purge the deleted track from local `.m3u8` playlists on both devices (ADR-0007).

Steps are idempotent and resumable: a partial failure (the phone disconnected) must not leave dangling references — unfinished steps are retried from the task journal.

## Consequences

**Benefits:**

- A guaranteed consistent state of the DB, both devices and playlists within a single operation.
- Soft delete preserves history for synchronization queries.

**Trade-offs:**

- The operation is not atomic (three systems) — a journal/idempotency and a clear Task Progress status are needed.
- Recovery from soft delete is a future feature; the current contract implies the physical layer is irreversible.
