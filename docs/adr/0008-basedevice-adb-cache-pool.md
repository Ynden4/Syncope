# ADR-0008: BaseDevice — WindowsDevice and AndroidDevice (ADB-only)

- **Status:** Accepted
- **Date:** 2026-10-10
- **Source:** `docs/базовая концепция.txt` (RU), §4.3

## Context

Synchronization operates on two physically different storage nodes: the local Windows filesystem and an Android phone. Their capabilities differ (no direct file access on Android), so a unified interface with a special transport for the phone is needed.

## Decision

`BaseDevice` — the interface of a physical/logical storage node (scanning, read/write, deletion, file presence status).

- **`WindowsDevice`:** direct access to the local filesystem via `pathlib`.
- **`AndroidDevice` (ADB-only at start):**
  - interaction via the `adb` CLI (USB and Wi-Fi `adb connect` mode), calls through `asyncio.subprocess` (ADR-0002);
  - directory scanning — `adb shell`;
  - file transfer — `adb push` / `adb pull`;
  - deletion — `adb shell rm`.
- **Caching pool:** when byte-level analysis/hashing is required but impossible or inefficient on Android itself, file **slices** are downloaded into a temporary PC cache. Slice size and the number of concurrent workers come from the `hashing` config section (`concurrent_cache_workers`).

## Consequences

**Benefits:**

- All synchronization logic works with a uniform `BaseDevice`, unaware of the transport.
- The slice cache makes `fast_hash` on the phone a cheap operation.

**Trade-offs:**

- `adb` is an external system dependency (must be in PATH, the device must be authorized).
- Transfers are long and interruptible — progress and timeouts belong to the task subsystem (Task Progress, ADR-0001).
