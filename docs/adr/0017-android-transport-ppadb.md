# ADR-0017: Android Transport — Abandoning the `adb` CLI for `pure-python-adb-reborn`

- **Status:** Accepted (amends the transport part of [ADR-0008](0008-basedevice-adb-cache-pool.md); motivated the runtime raise in [ADR-0016](0016-python312-runtime.md); client library superseded by [ADR-0021](0021-android-transport-async-adbutils.md))
- **Date:** 2026-10-10
- **Source:** project decision

## Context

`AndroidDevice` (ADR-0008) was originally planned to talk to the phone by shelling out to the `adb` CLI via `asyncio.subprocess` and parsing its stdout (`adb shell …`, `adb push`, `adb pull`). This approach has well-known drawbacks: CLI output is version-dependent and must be parsed, every call spawns a process, and progress/cancellation are hard to control. A Python-native ADB client — `pure-python-adb-reborn` (import `ppadb`) — is now a project dependency; it is also the reason for the Python 3.12+ baseline (ADR-0016).

A hybrid transport (library with an `adb` CLI fallback) was considered and rejected: dual transports double the code, the test surface and behavioral divergence — exactly the problem the library solves. Common practice is a single transport behind the `BaseDevice` port.

## Decision

- The `AndroidDevice` transport is implemented exclusively on **`pure-python-adb-reborn`**.
- The `adb` CLI is **removed from the transport path**: no `asyncio.subprocess` calls to `adb`, no stdout parsing, **no CLI fallback**.
- Platform ADB remains responsible for connectivity itself: the ADB server, pairing / `adb connect`, and device authorization. The library replaces the *client* layer only.
- The transport stays isolated behind the `BaseDevice` contract (ADR-0003, ADR-0008), so the client library remains swappable.

## Consequences

**Benefits:**

- Protocol-level operations as typed Python calls; progress and cancellation are controllable per operation.
- No process spawning per operation; slices for the hashing cache pool (ADR-0008) are ordinary reads.
- The transport is unit-testable against a stub without the CLI.

**Trade-offs:**

- A third-party client now sits in the transport path; its protocol compatibility tracks the ADB server version.
- Connectivity setup (server start, pairing, `adb connect`) remains a platform responsibility and must be documented for users.
- A future return to the CLI would require a separate ADR revisiting this decision.
