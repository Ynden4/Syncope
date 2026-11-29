"""Scoped matching reads: physical roots, exclusions, tombstones and snapshots."""

from __future__ import annotations

from collections.abc import Sequence

from sqlalchemy import event

from factories.matching import make_observation
from syncope.application.matching.ports import MatchingSideScope, MatchSide
from syncope.db.database import Database
from syncope.domain.devices.models import DeviceId, DeviceKind
from syncope.domain.tracks.models import (
    Track,
    TrackDuration,
    TrackId,
    TrackLocationObservation,
    TrackTags,
)


def observed_track(
    track_id: str,
    observations: Sequence[TrackLocationObservation],
    *,
    is_deleted: bool = False,
    filename: str = "song.mp3",
) -> Track:
    return Track(
        filename=filename,
        duration=TrackDuration(100),
        tags=TrackTags(artist="Artist", title="Title"),
        locations=frozenset(item.location for item in observations),
        track_id=TrackId(track_id),
        is_deleted=is_deleted,
        observations=tuple(observations),
    )


async def add(database: Database, *tracks: Track) -> None:
    async with database.unit_of_work() as unit:
        await unit.tracks.add_tracks(list(tracks))
        await unit.commit()


def side(
    *,
    device_id: str = "pc",
    kind: DeviceKind = DeviceKind.WINDOWS,
    roots: tuple[str, ...] = (),
    denied: tuple[str, ...] = (),
    excluded: tuple[str, ...] = (),
    match_side: MatchSide = MatchSide.LOCAL,
    limit: int = 100_000,
) -> MatchingSideScope:
    return MatchingSideScope(
        device_id=DeviceId(device_id),
        kind=kind,
        side=match_side,
        roots=roots,
        denied=denied,
        excluded=excluded,
        limit=limit,
    )


async def load(database: Database, scope: MatchingSideScope) -> tuple:
    async with database.unit_of_work() as unit:
        return await unit.matching_reads.load_side(scope)


async def test_pair_scope_uses_roots_exclusions_and_windows_case_folding(database: Database) -> None:
    inside = observed_track(
        "inside",
        (make_observation(raw_path=r"C:\Music\Artist\a.mp3"),),
    )
    case_variant = observed_track(
        "case",
        (make_observation(raw_path=r"c:\music\Artist\d.mp3"),),
    )
    outside = observed_track(
        "outside",
        (make_observation(raw_path=r"D:\Other\b.mp3"),),
    )
    excluded = observed_track(
        "excluded",
        (make_observation(raw_path=r"C:\Music\Skip\c.mp3"),),
    )
    await add(database, inside, case_variant, outside, excluded)

    tracks = await load(database, side(roots=(r"C:\Music",), excluded=(r"C:\Music\Skip",)))

    assert [track.track_id.value for track in tracks] == ["case", "inside"]


async def test_explicitly_empty_scope_returns_no_locations(database: Database) -> None:
    local = observed_track("local", (make_observation(raw_path=r"D:\Other\b.mp3"),))
    other_device = observed_track(
        "other",
        (make_observation(device_id="phone", raw_path="/storage/emulated/0/Music/a.mp3"),),
    )
    await add(database, local, other_device)

    tracks = await load(database, side())

    assert tracks == ()


async def test_nested_playlist_only_root_is_denied_and_deeper_track_root_reallowed(database: Database) -> None:
    allowed = observed_track("allowed", (make_observation(raw_path=r"C:\Music\A.mp3"),))
    denied = observed_track("denied", (make_observation(raw_path=r"C:\Music\Playlists\B.mp3"),))
    deeper = observed_track("deeper", (make_observation(raw_path=r"C:\Music\Playlists\More\C.mp3"),))
    sibling = observed_track("sibling", (make_observation(raw_path=r"C:\Music2\D.mp3"),))
    await add(database, allowed, denied, deeper, sibling)

    tracks = await load(
        database,
        side(
            roots=(r"C:\Music", r"C:\Music\Playlists\More"),
            denied=(r"C:\Music\Playlists",),
        ),
    )

    assert [track.track_id.value for track in tracks] == ["allowed", "deeper"]


async def test_limit_is_not_consumed_by_outside_locations(database: Database) -> None:
    await add(
        database,
        observed_track("outside-a", (make_observation(raw_path=r"D:\Other\a.mp3"),)),
        observed_track("outside-b", (make_observation(raw_path=r"D:\Other\b.mp3"),)),
        observed_track("inside", (make_observation(raw_path=r"C:\Music\c.mp3"),)),
    )

    tracks = await load(database, side(roots=(r"C:\Music",), limit=1))

    assert [track.track_id.value for track in tracks] == ["inside"]


async def test_android_scope_is_case_sensitive(database: Database) -> None:
    exact = observed_track(
        "exact",
        (make_observation(device_id="phone", raw_path="/storage/emulated/0/Music/a.mp3"),),
    )
    wrong_case = observed_track(
        "wrong-case",
        (make_observation(device_id="phone", raw_path="/storage/emulated/0/music/b.mp3"),),
    )
    await add(database, exact, wrong_case)

    tracks = await load(
        database,
        side(
            device_id="phone",
            kind=DeviceKind.ANDROID,
            roots=("/storage/emulated/0/Music",),
        ),
    )

    assert [track.track_id.value for track in tracks] == ["exact"]


async def test_observations_and_duplicate_locations_are_filtered_to_scope(database: Database) -> None:
    in_scope_one = make_observation(raw_path=r"C:\Music\Artist\a.mp3", size=10)
    in_scope_two = make_observation(raw_path=r"C:\Music\Artist\b.mp3", size=20)
    out_of_scope = make_observation(raw_path=r"D:\Other\c.mp3", size=30)
    track = observed_track("track", (in_scope_one, in_scope_two, out_of_scope))
    await add(database, track)

    tracks = await load(database, side(roots=(r"C:\Music",)))

    assert len(tracks) == 1
    assert [item.location.raw_path for item in tracks[0].observations] == [
        r"C:\Music\Artist\a.mp3",
        r"C:\Music\Artist\b.mp3",
    ]


async def test_soft_deleted_tracks_are_excluded(database: Database) -> None:
    await add(
        database,
        observed_track("live", (make_observation(),)),
        observed_track("deleted", (make_observation(raw_path=r"C:\Music\deleted.mp3"),), is_deleted=True),
    )

    tracks = await load(database, side(roots=(r"C:\Music",)))

    assert [track.track_id.value for track in tracks] == ["live"]


async def test_scoped_read_uses_a_bounded_number_of_queries(database: Database) -> None:
    tracks = [
        observed_track(f"t{index}", (make_observation(raw_path=rf"C:\Music\t{index}.mp3"),)) for index in range(5)
    ]
    await add(database, *tracks)
    statements: list[str] = []

    def before_cursor_execute(conn: object, cursor: object, statement: str, *args: object) -> None:
        statements.append(statement)

    event.listen(database.engine.sync_engine, "before_cursor_execute", before_cursor_execute)
    try:
        found = await load(database, side(roots=(r"C:\Music",)))
    finally:
        event.remove(database.engine.sync_engine, "before_cursor_execute", before_cursor_execute)

    assert len(found) == 5
    assert len([statement for statement in statements if statement.lstrip().upper().startswith("SELECT")]) == 2


async def test_both_sides_share_one_read_snapshot(database: Database) -> None:
    await add(
        database,
        observed_track("local", (make_observation(raw_path=r"C:\Music\local.mp3"),)),
        observed_track(
            "remote-before",
            (make_observation(device_id="phone", raw_path="/storage/emulated/0/Music/before.mp3"),),
        ),
    )
    local_scope = side(roots=(r"C:\Music",))
    remote_scope = side(
        device_id="phone",
        kind=DeviceKind.ANDROID,
        roots=("/storage/emulated/0/Music",),
        match_side=MatchSide.REMOTE,
    )

    async with database.unit_of_work() as snapshot:
        await snapshot.begin_read()
        local = await snapshot.matching_reads.load_side(local_scope)
        await add(
            database,
            observed_track(
                "remote-after",
                (make_observation(device_id="phone", raw_path="/storage/emulated/0/Music/after.mp3"),),
            ),
        )
        remote = await snapshot.matching_reads.load_side(remote_scope)

    assert [track.track_id.value for track in local] == ["local"]
    assert [track.track_id.value for track in remote] == ["remote-before"]
