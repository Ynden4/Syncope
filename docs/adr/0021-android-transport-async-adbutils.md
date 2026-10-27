# ADR-0021: Android Transport — `async_adbutils` Replaces `pure-python-adb-reborn`

- **Status:** Accepted (amends [ADR-0017](0017-android-transport-ppadb.md) and the transport part of [ADR-0008](0008-basedevice-adb-cache-pool.md); supersedes the original motivation of [ADR-0016](0016-python312-runtime.md))
- **Date:** 2026-10-26
- **Source:** project decision (hands-on experience with `pure-python-adb-reborn`)

## Context

[ADR-0017](0017-android-transport-ppadb.md) moved the `AndroidDevice` transport off the `adb` CLI onto a single Python-native client — `pure-python-adb-reborn` (import `ppadb`) — and rejected a hybrid CLI fallback. That structural decision stands: one library transport behind the `BaseDevice` port, no CLI.

Hands-on use, however, has shown `pure-python-adb-reborn` to be awkward and unpleasant to work with as an API. The transport is still unimplemented (`infra/adb` is an empty package), so switching the client library now costs nothing but the dependency list and the records. `async_adbutils` — an asyncio-native ADB client — is the replacement; it fits the async-first runtime (ADR-0002) directly.

This record supersedes the `pure-python-adb-reborn` mentions in [ADR-0002](0002-async-first-runtime.md) (I/O bullet), [ADR-0008](0008-basedevice-adb-cache-pool.md) (AndroidDevice transport), [ADR-0016](0016-python312-runtime.md) (baseline motivation) and [ADR-0017](0017-android-transport-ppadb.md) (the client choice itself).

## Decision

- The `AndroidDevice` transport is implemented exclusively on **`async_adbutils`**.
- `pure-python-adb-reborn` is **dropped**; `async_adbutils` takes its place in `pyproject.toml` together with the `infra/adb` implementation.
- Everything else in ADR-0017 remains in force:
  - the `adb` CLI is **not** used by the transport — no `asyncio.subprocess` calls to `adb`, no stdout parsing, **no CLI fallback**;
  - platform ADB remains responsible for connectivity itself: the ADB server, pairing / `adb connect`, and device authorization. The library replaces the *client* layer only;
  - the transport stays isolated behind the `BaseDevice` contract (ADR-0003, ADR-0008), so the client library remains swappable.
- The Python 3.12+ baseline (ADR-0016) is **kept**; its original motivation (the `pure-python-adb-reborn` requirement) no longer applies. The baseline now stands on the project's own runtime and tooling standard.
- Concrete API usage and ADB-server compatibility of `async_adbutils` are verified at `infra/adb` implementation time; this record fixes the choice of library, not its call-level surface.

## Consequences

**Benefits:**

- The transport is written as plain `async` code against an asyncio-native client, matching the rest of the runtime (ADR-0002).
- `ppadb` ergonomics workarounds are not carried over.

**Trade-offs:**

- A third-party client remains in the transport path; its protocol compatibility tracks the ADB server version.
- Until `infra/adb` is implemented, `pyproject.toml` still lists the superseded `pure-python-adb-reborn`; the dependency swap rides with the implementation and must regenerate `uv.lock`.
- Returning to `ppadb` or to the `adb` CLI would require a separate ADR revisiting this record and ADR-0017.
