# ADR-0012: Extension Modules — BaseSource / BaseDownloader

- **Status:** Accepted (contract; modules are future scope)
- **Date:** 2026-10-10
- **Source:** `docs/базовая концепция.txt` (RU), §7 (pipeline future scope)

## Context

Growing the media library and enriching its data is an open task: sources (video hostings, music services), recognition of unnamed files, bulk tag layout. All of it must plug in without bloating the core.

## Decision

- A single abstract source interface: **`BaseSource` / `BaseDownloader`** (domain contracts in `domain/sources`, implementations in `plugins/`).
- Planned modules (the list is roughly half of the actual plan):
  1. **`plugins/ytdlp`** — background audio fetching from video hostings via the `yt-dlp` CLI (`asyncio.subprocess`), with tagging and bitrate validation;
  2. **`plugins/vk_music`** — integration based on a reverse-engineered API (`aiohttp` + `jmespath` for declarative JSON extraction);
  3. **`plugins/shazamio`** — batch recognition of unnamed audio files with proxy rotation;
  4. **`plugins/tag_organizer`** — automatic file layout and renaming by structured masks (based on `mutagen`).
- New modules are added by implementing the contract without touching the core; other integrations will be specified at later stages.

## Consequences

**Benefits:**

- Extensibility without modifying the Sync/Catalog Engine.
- A single contract lets download results flow through the same catalog/matching/synchronization path.

**Trade-offs:**

- External APIs (VK, hostings) are unstable and legally gray — modules are isolated in `plugins/` so their failures do not touch the core.
- Result quality (bitrate, tags) requires validation at the library entrance.
