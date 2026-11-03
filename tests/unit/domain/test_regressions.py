"""Regression coverage for the domain review (ADR-0020). No physical file I/O."""

from dataclasses import FrozenInstanceError, replace
from datetime import datetime
from pathlib import PurePath, PurePosixPath, PureWindowsPath

import pytest

from factories.devices import make_android_device, make_root, make_windows_device
from factories.paths import make_canonical, make_location
from factories.snapshots import DEFAULT_TAKEN_AT, make_snapshot, make_track_snapshot
from factories.tracks import make_duration, make_tags, make_track
from syncope.domain.deletion.models import DeletionPlan, DeletionStep
from syncope.domain.devices.errors import InvalidDeviceRootsError
from syncope.domain.devices.models import DeviceId, DeviceKind
from syncope.domain.matching.errors import InvalidMatchEvidenceError
from syncope.domain.matching.models import MatchEvidence, TrackMatch
from syncope.domain.paths.errors import InvalidPathError
from syncope.domain.paths.models import DeviceLocation, RelativePath
from syncope.domain.paths.normalize import to_canonical, to_locations, to_target
from syncope.domain.playlists.errors import InvalidPlaylistFilterError
from syncope.domain.playlists.filters import (
    PlaylistQuery,
    PlaylistsContainingTrackFilter,
    PlaylistSortField,
    RegexPlaylistFilter,
    SortPlaylistsFilter,
)
from syncope.domain.snapshots.compare import compare_snapshots
from syncope.domain.snapshots.errors import InvalidDeviceSnapshotError, SnapshotCoverageError
from syncope.domain.snapshots.models import DeviceSnapshot, SnapshotScopeKind
from syncope.domain.sync.errors import InvalidSyncActionError
from syncope.domain.sync.models import SyncAction, SyncActionKind, SyncConflict, SyncPlan, SyncTopology
from syncope.domain.tracks.errors import InvalidTrackFilterError, InvalidTrackIdError
from syncope.domain.tracks.filters import (
    LimitTrackFilter,
    RegexTarget,
    RegexTrackFilter,
    SortTracksFilter,
    TrackFilter,
    TrackInPlaylistFilter,
    TrackQuery,
    TrackSortField,
)
from syncope.domain.tracks.models import Track, TrackId, TrackList, TrackMetaHash


@pytest.mark.parametrize(
    "path",
    [
        PurePosixPath("../outside.mp3"),
        PurePosixPath("/outside.mp3"),
        PureWindowsPath("D:/outside.mp3"),
        PureWindowsPath("C:outside.mp3"),
        PurePosixPath(r"Artist\..\..\outside.mp3"),
        PurePosixPath("a/../b.mp3"),
        PurePosixPath("bad\x00name.mp3"),
    ],
)
def test_unsafe_relative_paths_are_rejected(path: PurePath) -> None:
    with pytest.raises(InvalidPathError):
        RelativePath(path)


def test_canonical_identity_survives_platform_conversion() -> None:
    pc, phone = make_windows_device(), make_android_device()
    canonical = to_canonical(make_location(), pc)
    assert canonical is not None
    target = to_target(canonical, phone)
    assert target is not None
    assert to_canonical(target, phone) == canonical
    assert canonical.path.value == PurePosixPath("Artist/song.mp3")
    assert to_canonical(to_locations(canonical, pc)[0], pc) == canonical


@pytest.mark.parametrize(
    "name", ["CON.mp3", "AUX", "NUL.flac", "COM1.mp3", "bad:name.mp3", "bad?.mp3", "song.", "song "]
)
def test_nonportable_windows_names_are_rejected(name: str) -> None:
    with pytest.raises(InvalidPathError):
        to_target(make_canonical(path=name), make_windows_device())


def test_raw_parent_traversal_is_rejected() -> None:
    with pytest.raises(InvalidPathError):
        to_canonical(make_location(raw_path="C:/Music/../private.mp3"), make_windows_device())


@pytest.mark.parametrize("raw", ["Music", "C:Music", "C:/Music/../Other", "C:/Music\x00"])
def test_invalid_device_roots_are_rejected(raw: str) -> None:
    with pytest.raises(InvalidDeviceRootsError):
        make_windows_device(roots=(make_root(raw),))


def test_conflicting_equivalent_roots_are_rejected() -> None:
    with pytest.raises(InvalidDeviceRootsError):
        make_windows_device(roots=(make_root("C:/Music", "one"), make_root("c:/music", "two")))


def test_excluded_parent_of_target_is_rejected() -> None:
    with pytest.raises(InvalidDeviceRootsError):
        make_windows_device(excluded=(make_root("c:/"),))


def test_track_identity_is_stable_and_not_a_metadata_hash() -> None:
    first, second = (
        make_track(tags=make_tags(artist=None, title=None)),
        make_track(tags=make_tags(artist=None, title=None)),
    )
    assert first.track_id != second.track_id
    assert first.meta_hash == second.meta_hash
    identity, meta_hash = first.track_id, first.meta_hash
    first.tags = replace(first.tags, title="Edited")
    first.locations = frozenset()
    assert first.track_id == identity
    assert first.meta_hash != meta_hash
    with pytest.raises(AttributeError):
        first.track_id = TrackId()


def test_empty_track_id_is_a_domain_error() -> None:
    with pytest.raises(InvalidTrackIdError):
        TrackId(" ")


def test_meta_hash_payload_has_no_delimiter_collision() -> None:
    assert TrackMetaHash.from_meta("a|b", "c", make_duration()) != TrackMetaHash.from_meta("a", "b|c", make_duration())


def test_collection_removes_by_stable_id_despite_changed_presence() -> None:
    original = make_track()
    detached = replace(original, filename="renamed.mp3", locations=frozenset())
    collection = TrackList([original, original])
    assert detached in collection
    collection.remove(detached)
    assert list(collection) == [original]


def test_collection_extend_does_not_compare_each_pair() -> None:
    class ComparisonForbiddenTrack(Track):
        def __eq__(self, other: object) -> bool:
            raise AssertionError("append must not perform duplicate searches")

    items = [ComparisonForbiddenTrack(str(i), make_duration()) for i in range(1000)]
    collection = TrackList([])
    collection.extend(iter(items))
    assert len(collection) == 1000


@pytest.mark.parametrize("locations", [frozenset(), frozenset({make_location()})])
def test_omni_delete_purges_devices_without_audio_files(locations: frozenset[DeviceLocation]) -> None:
    from syncope.domain.devices.scan import FilePrecondition

    track = make_track(locations=locations)
    preconditions = {location: FilePrecondition(1, DEFAULT_TAKEN_AT) for location in locations}
    plan = DeletionPlan.for_track(
        track,
        playlist_devices=[DeviceId("phone"), DeviceId("pc"), DeviceId("phone")],
        preconditions=preconditions,
        devices=(make_windows_device(), make_android_device()),
    )
    assert [step.target for step in plan.steps if step.step is DeletionStep.PURGE_PLAYLISTS] == [
        DeviceId("pc"),
        DeviceId("phone"),
    ]
    old_steps = tuple((step.step, step.target) for step in plan.steps)
    track.locations = None
    track.tags = replace(track.tags, title="Changed after planning")
    assert plan.track_id == track.track_id
    assert tuple((step.step, step.target) for step in plan.steps) == old_steps
    with pytest.raises(AttributeError):
        plan.steps[0].target = DeviceId("other")
    with pytest.raises(FrozenInstanceError):
        plan.track_id = TrackId()


def test_snapshot_rejects_platform_equivalent_duplicate_paths() -> None:
    a = make_track_snapshot(location=make_location(raw_path="C:/Music/a.mp3"))
    b = replace(a, location=make_location(raw_path=r"c:\music\a.mp3"), size=10)
    with pytest.raises(InvalidDeviceSnapshotError):
        make_snapshot(entries=(a, b))


def test_windows_path_spelling_change_is_not_file_addition_or_deletion() -> None:
    a = make_track_snapshot(location=make_location(raw_path="C:/Music/a.mp3"))
    b = replace(a, location=make_location(raw_path=r"c:\music\a.mp3"))
    diff = compare_snapshots(make_snapshot(entries=(a,)), make_snapshot(entries=(b,)))
    assert not diff.added and not diff.removed and not diff.modified
    assert diff.unchanged == (b,)


def test_android_path_case_remains_significant() -> None:
    a = make_track_snapshot(location=make_location("phone", "/Music/a.mp3"))
    old = DeviceSnapshot(DeviceId("phone"), DEFAULT_TAKEN_AT, (a,), DeviceKind.ANDROID, ("/Music",), complete=True)
    new = replace(old, entries=(replace(a, location=make_location("phone", "/Music/A.mp3")),))
    diff = compare_snapshots(old, new)
    assert len(diff.added) == len(diff.removed) == 1


@pytest.mark.parametrize(
    "change",
    [
        {"complete": False},
        {"scope": ("C:/Other",)},
        {"scope_kind": SnapshotScopeKind.LOCATIONS},
        {"excluded": ("C:/Music/Temp",)},
    ],
)
def test_incompatible_or_incomplete_snapshot_is_not_deletion_evidence(change: dict[str, object]) -> None:
    old = make_snapshot()
    with pytest.raises(SnapshotCoverageError):
        compare_snapshots(old, replace(old, **change))


def test_snapshot_is_incomplete_unless_explicitly_declared_complete() -> None:
    snapshot = DeviceSnapshot(DeviceId("pc"), DEFAULT_TAKEN_AT, (), DeviceKind.WINDOWS, ("C:/Music",))
    assert snapshot.complete is False
    with pytest.raises(SnapshotCoverageError):
        compare_snapshots(snapshot, snapshot)


def test_explicit_locations_scope_tracks_requested_but_missing_files() -> None:
    a = make_track_snapshot(location=make_location(raw_path="C:/Music/a.mp3"))
    old = replace(make_snapshot(entries=(a,)), scope_kind=SnapshotScopeKind.LOCATIONS, scope=(a.location.raw_path,))
    diff = compare_snapshots(old, replace(old, entries=()))
    assert diff.removed == (a,)


def test_snapshot_rejects_out_of_scope_and_excluded_entries() -> None:
    a = make_track_snapshot(location=make_location())
    with pytest.raises(InvalidDeviceSnapshotError):
        replace(make_snapshot(entries=(a,)), scope=("C:/Other",))
    with pytest.raises(InvalidDeviceSnapshotError):
        replace(make_snapshot(entries=(a,)), excluded=("C:/Music/Artist",))


@pytest.mark.parametrize("score", [float("nan"), float("inf"), -float("inf"), -0.1, 1.1])
def test_matching_rejects_nonfinite_or_out_of_range_scores(score: float) -> None:
    with pytest.raises(InvalidMatchEvidenceError):
        MatchEvidence("tags", score)


def test_plugin_rules_and_repeated_categories_have_separate_identifiers() -> None:
    evidence = (
        MatchEvidence("tags", 0.9, "strict-tags"),
        MatchEvidence("tags", 0.7, "fuzzy-tags"),
        MatchEvidence("plugin:fingerprint", 1.0, "fingerprint"),
    )
    match = TrackMatch(make_track(), make_track(), evidence)
    assert match.get_scores() == {"strict-tags": 0.9, "fuzzy-tags": 0.7, "fingerprint": 1.0}
    with pytest.raises(InvalidMatchEvidenceError):
        replace(match, evidence=(evidence[0], evidence[0]))


def test_copy_action_fixes_separate_source_and_flat_destination() -> None:
    source = make_location(raw_path="C:/Music/Artist/Album/song.mp3")
    target = make_location("phone", "/Music/song.mp3")
    action = SyncAction(
        SyncActionKind.COPY, make_canonical(path="Artist/Album/song.mp3"), target, source, 100, DEFAULT_TAKEN_AT
    )
    assert action.source == source and action.target == target
    assert action.path.slot == "music"
    with pytest.raises(FrozenInstanceError):
        action.target = source


@pytest.mark.parametrize(
    "kwargs",
    [
        {},
        {"expected_size": -1, "expected_modified_at": DEFAULT_TAKEN_AT},
        {"expected_size": 10, "expected_modified_at": datetime(2026, 1, 1)},
    ],
)
def test_destructive_action_requires_valid_observed_file_preconditions(kwargs: dict[str, object]) -> None:
    with pytest.raises(InvalidSyncActionError):
        SyncAction(SyncActionKind.DELETE, make_canonical(), make_location(), **kwargs)


def test_query_copies_membership_ids_and_does_not_retain_mutable_tracks() -> None:
    from syncope.domain.playlists.models import PlaylistId

    playlist_id = PlaylistId("one")
    ids = [playlist_id]
    membership = TrackInPlaylistFilter(ids)
    ids.clear()
    assert membership.playlist_ids == (playlist_id,)
    track = make_track()
    containing = PlaylistsContainingTrackFilter(track.track_id)
    track.tags = replace(track.tags, title="Edited")
    assert containing.track_id == track.track_id
    assert hash(containing)


@pytest.mark.parametrize("pattern", ["[", "(", "a" * 513])
def test_regex_criteria_validate_syntax_and_length(pattern: str) -> None:
    with pytest.raises(InvalidTrackFilterError):
        RegexTrackFilter(pattern, RegexTarget.TITLE)
    with pytest.raises(InvalidPlaylistFilterError):
        RegexPlaylistFilter(pattern)


def test_query_rejects_conflicting_limits_unknown_filters_and_duplicate_sort_fields() -> None:
    with pytest.raises(InvalidTrackFilterError):
        TrackQuery((LimitTrackFilter(1), LimitTrackFilter(2)))
    with pytest.raises(InvalidTrackFilterError):
        TrackQuery((TrackFilter(),))
    with pytest.raises(InvalidTrackFilterError):
        TrackQuery((SortTracksFilter(TrackSortField.TITLE), SortTracksFilter(TrackSortField.TITLE)))
    with pytest.raises(InvalidPlaylistFilterError):
        PlaylistQuery((SortPlaylistsFilter(PlaylistSortField.NAME), SortPlaylistsFilter(PlaylistSortField.NAME)))


def test_query_owns_immutable_directive_sequence_and_defaults_to_live_tracks() -> None:
    directives = [LimitTrackFilter(5)]
    query = TrackQuery(directives)
    directives.clear()
    assert query.filters == (LimitTrackFilter(5),)
    assert not query.include_deleted
    assert TrackQuery(include_deleted=True).include_deleted


def test_sync_plan_refuses_unresolved_conflicts_and_repeated_targets() -> None:
    action = SyncAction(
        SyncActionKind.DELETE,
        make_canonical(),
        make_location(),
        expected_size=100,
        expected_modified_at=DEFAULT_TAKEN_AT,
    )
    plan = SyncPlan(SyncTopology.MASTER_PC, actions=[action, action])
    with pytest.raises(InvalidSyncActionError):
        plan.validate_for_execution([make_windows_device()])
    plan.actions.pop()
    plan.validate_for_execution([make_windows_device()])
    plan.conflicts.append(SyncConflict(make_canonical(), DeviceId("pc"), DeviceId("phone")))
    with pytest.raises(InvalidSyncActionError):
        plan.validate_for_execution([make_windows_device()])


def test_sync_plan_rejects_case_only_windows_collisions() -> None:
    first = SyncAction(
        SyncActionKind.DELETE,
        make_canonical(),
        make_location(raw_path="C:/Music/song.mp3"),
        expected_size=100,
        expected_modified_at=DEFAULT_TAKEN_AT,
    )
    second = replace(first, target=make_location(raw_path=r"c:\music\SONG.mp3"))
    with pytest.raises(InvalidSyncActionError):
        SyncPlan(SyncTopology.MASTER_PC, actions=[first, second]).validate_for_execution([make_windows_device()])


def test_sync_plan_rejects_operations_outside_current_library_scope() -> None:
    action = SyncAction(
        SyncActionKind.DELETE,
        make_canonical(),
        make_location(raw_path="C:/Private/song.mp3"),
        expected_size=100,
        expected_modified_at=DEFAULT_TAKEN_AT,
    )
    with pytest.raises(InvalidSyncActionError):
        SyncPlan(SyncTopology.MASTER_PC, actions=[action]).validate_for_execution([make_windows_device()])


@pytest.mark.parametrize("raw", ["song.mp3", "../song.mp3", "C:relative.mp3", "C:/Music/../song.mp3"])
def test_device_locations_cannot_encode_relative_or_traversing_targets(raw: str) -> None:
    with pytest.raises(InvalidPathError):
        make_location(raw_path=raw)
