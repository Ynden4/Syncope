# ADR-0001: Headless Core with an Isolated Telegram UI

- **Status:** Accepted; clarified by [ADR-0026](0026-application-tasks-device-slice.md) (foreground CLI first, Telegram deferred)
- **Date:** 2026-10-10
- **Source:** `docs/базовая концепция.txt` (RU), §1 (key paradigms), §6 (user interface)

## Context

Syncope is a local service, and controlling it from a phone is convenient. At the same time, coupling business logic to a specific interface kills flexibility: the core must live autonomously, while the UI must be a replaceable "control panel".

## Decision

- The core (Sync/Catalog Engine) exists autonomously from any interface.
- The Telegram bot (`aiogram 3.x` + `aiogram-dialog`) is an external control panel and a state visualizer — not a place for business logic.
- Authorization is strictly via a `user_id` allowlist.
- Confirmed must-have functionality:
  - **Search & Omni-Delete:** input state machine → library search (metadata/names) → track card (bitrate, size, duration, presence on devices) → "Delete everywhere" action.
  - **Settings UI:** visual editing of `config.yaml` parameters without manual file editing.
  - **Task Progress:** indication of background processes (scanning, caching over ADB, sync progress).
- UI layer: `ui/telegram/{dialogs,keyboards,middlewares,presenters}` + DTOs for presentation.

### Current delivery boundary (ADR-0026)

The first implemented interface is a thin foreground CLI for device registry,
read-only scans and durable task history. Application services remain independent
of both CLI and Telegram. The bot, settings UI and background service control
remain future interfaces: durable history does not mean execution survives CLI
exit. Cancellation is Ctrl+C or the owner application's API, not remote IPC.

## Consequences

**Benefits:**

- The core is testable and runnable without the bot; a CLI/Web panel can be added later without touching the engines.
- Business logic is not tied to the Telegram API.

**Trade-offs:**

- A presenters/DTO layer is needed (view-model duplication).
- Complex dialog flows rely on `aiogram-dialog` state machines.
