# ADR-0035: Exclusive-claim playlist creation without hard links

## Status

Accepted. This record amends decisions 6 and 10 of
[ADR-0031](0031-playlist-sync.md) and keeps the create-missing policy of
[ADR-0034](0034-playlist-missing-cleanup.md). The no-overwrite, no-copy and
fail-stop rules remain in force.

## Context

ADR-0031 decision 10 required Android playlist creation to publish through a
same-filesystem hard link or report `create_unavailable`. That protects against
replacing a foreign target, but hard links are not part of the Android primary
shared-storage contract: `/storage/emulated/0` is normally exposed through
FUSE or sdcardfs, where `link()`/`ln` is denied. The limitation observed on the
emulator is therefore representative of many real devices, not an emulator
quirk. A user-created empty playlist or a replaced playlist cannot be used to
work around it either, because a create plan must prove an absent target and
must never overwrite.

The transport already owns a verified exclusive-publication primitive for
catalog copies: `exclusive_publish` opens the final path with noclobber
(`O_CREAT|O_EXCL`-equivalent shell redirection), copies a staging payload
through that one descriptor, verifies size/mtime and the open file identity,
and reports partial outcomes explicitly. The same implementation also owns a
proven no-copy exact rename (`mv --no-copy -fT` or probed Toybox `mv -fT`).
These two primitives are enough to create a playlist without hard links.

## Decision

1. **Strategy order.** Playlist create first keeps the existing hard-link
   strategy when its owned probe succeeds. When hard links are unavailable, it
   uses a new **exclusive-claim + no-copy rename** strategy. If neither
   strategy is proven on the exact target filesystem, it still reports
   `create_unavailable`.
2. **Classify the claim marker.** The follower target is first claimed with an
   exclusive one-line marker:
   `#SYNCOPE-CLAIM <32 lowercase hex token>\n`. The marker is intentionally not
   a valid strict M3U8 playlist, so a scanner cannot mistake an unfinished
   create for a usable playlist. The marker format lives in the domain
   publication contract and is parsed by both the ADB publisher and playlist
   reads.
3. **Prove both primitives.** The capability probe must verify all of:
   - exclusive creation of a unique claim marker and unchanged bytes on a
     second attempt;
   - a same-directory no-copy rename whose source inode/device survives at the
     destination;
   - exact marker readback and cleanup in an owned probe directory.

   A successful probe is required on the exact target filesystem; a successful
   probe elsewhere on the device is not reused.
4. **Create protocol.** After the durable step starts and the parent chain is
   ensured:
   - reject an already occupied target before any publication;
   - create the claim exclusively through the verified exclusive-publication
     primitive;
   - write the complete output into an owned same-directory staging file and
     verify its bytes;
   - re-read the claim and require the exact token, regular-file type, size and
     mtime immediately before publication;
   - rename the staging file over the claim with the proven no-copy rename;
   - verify the published size and SHA-256 and the root identity;
   - persist the created-pair link with compare-and-swap only after verified
     publication.

   No playlist content is copied into the final path. The only copied bytes are
   the small claim marker; the user-visible playlist becomes visible through
   the atomic rename.
5. **Failure and recovery.** A claim can remain if the process is interrupted
   before rename. Playlist reads recognize the marker and return the blocking
   issue `playlist_create_claim_present`; the planner never overwrites the
   claim and never replays the create automatically. Recovery is inspect-only:
   confirm that the file is the exact `#SYNCOPE-CLAIM` marker, remove it
   manually, then create a new plan. A failed create that left a claim reports
   `PlaylistPublishUncertain`; a claim that cannot be cleaned is never reported
   as a clean rejection.
6. **No regression to replacement.** Replacement continues to use the exact
   original digest, step backup and proven no-copy rename from ADR-0031. Claim
   creation does not weaken replacement guards, mutate audio, or delete
   catalog tracks. A claim is not a valid playlist and a missing master
   playlist cleanup sees it as a blocking issue, not as an absent file.
7. **Plan and link semantics.** A claim token is generated at apply time and
   is not trusted from the plan. The created-pair link is still the last
   durable action and remains protected by the existing compare-and-swap
   contract.

## Consequences

- Create-missing works on Android shared storage without hard links, which is
  the common real-device configuration.
- The final playlist is published atomically and never replaces a pre-existing
  target; a crash leaves a recognizable, blocking claim rather than an
  ambiguous partial playlist.
- A small claim-marker copy is an accepted exception to "no copy" because the
  playlist content itself is never copied and the marker is verified, tiny and
  invalid as a playlist.
- The residual check-then-rename window is the same class as the guarded
  replacement window already accepted by ADR-0031; a future native
  `renameat2(RENAME_NOREPLACE)` helper can remove it without changing the
  claim protocol.
- Devices that expose neither hard links nor exclusive creation/no-copy rename
  still report `create_unavailable`; they are never given a copy fallback.
