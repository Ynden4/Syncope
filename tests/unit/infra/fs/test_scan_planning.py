"""Unit tests for scan job planning."""

from pathlib import PureWindowsPath

from syncope.domain.devices.models import DeviceKind, path_key
from syncope.infra.fs.windows._scan import ScanJob, _plan_jobs, normalize_jobs


def _job(path: str, *, is_root: bool = True) -> ScanJob:
    pure = PureWindowsPath(path)
    return ScanJob(root=pure, path=pure, is_root=is_root)


def test_exact_jobs_are_deduplicated() -> None:
    first = _job(r"C:\Music")
    duplicate = _job(r"c:/music")

    assert normalize_jobs([first, duplicate]) == (first,)
    assert _plan_jobs([first, duplicate]) == ((first,), ())


def test_sibling_jobs_are_both_primary() -> None:
    first = _job(r"C:\Music")
    second = _job(r"D:\Music")

    primary, fallbacks = _plan_jobs([first, second])

    assert set(primary) == {first, second}
    assert fallbacks == ()


def test_nested_job_is_a_fallback_for_its_parent() -> None:
    outer = _job(r"C:\Music")
    inner = _job(r"C:\Music\Sub")

    primary, fallbacks = _plan_jobs([outer, inner])

    assert primary == (outer,)
    assert len(fallbacks) == 1
    fallback, covering = fallbacks[0]
    assert fallback == inner
    assert covering == path_key(DeviceKind.WINDOWS, str(outer.path))


def test_three_levels_keep_the_broadest_primary() -> None:
    outer = _job(r"C:\Music")
    middle = _job(r"C:\Music\Sub")
    inner = _job(r"C:\Music\Sub\Deep")

    primary, fallbacks = _plan_jobs([outer, middle, inner])

    assert primary == (outer,)
    assert {job for job, _ in fallbacks} == {middle, inner}
