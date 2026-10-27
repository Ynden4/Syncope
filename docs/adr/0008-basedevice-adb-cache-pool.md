# ADR-0008: BaseDevice — WindowsDevice and AndroidDevice (ADB-only)

- **Status:** Accepted — transport amended by [ADR-0017](0017-android-transport-ppadb.md) (`pure-python-adb-reborn` replaces `adb` CLI subprocess calls); layout and safety amended by [ADR-0020](0020-domain-safety-and-identity.md); client library amended by [ADR-0021](0021-android-transport-async-adbutils.md) (`async_adbutils` replaces `pure-python-adb-reborn`)
- **Date:** 2026-10-10
- **Source:** `docs/базовая концепция.txt` (RU), §4.3

## Context

Synchronization operates on two physically different storage nodes: the local Windows filesystem and an Android phone. Their capabilities differ (no direct file access on Android), so a unified interface with a special transport for the phone is needed.

## Decision

`BaseDevice` — the interface of a physical/logical storage node (scanning, read/write, deletion, file presence status).

- **`WindowsDevice`:** direct access to the local filesystem via `pathlib`.
- **`AndroidDevice` (ADB-only at start):**
  - interaction via the Python-native ADB client `pure-python-adb-reborn` (ADR-0016), USB and Wi-Fi (`adb connect`) modes;
  - directory scanning — remote `shell` listing;
  - file transfer — push / pull over the ADB sync protocol;
  - deletion — remote `shell rm`.
- **Caching pool:** when byte-level analysis/hashing is required but impossible or inefficient on Android itself, file **slices** are downloaded into a temporary PC cache. Slice size and the number of concurrent workers come from the `hashing` config section (`concurrent_cache_workers`).

## Consequences

**Benefits:**

- All synchronization logic works with a uniform `BaseDevice`, unaware of the transport.
- The slice cache makes `fast_hash` on the phone a cheap operation.

**Trade-offs:**

- Device connectivity still relies on the ADB stack (an authorized device / an established connection); the client library replaces only the CLI transport.
- Transfers are long and interruptible — progress and timeouts belong to the task subsystem (Task Progress, ADR-0001).
