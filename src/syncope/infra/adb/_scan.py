"""Observation engine for Android managed roots.

The implementation is split into planning, walking, explicit-location and
engine modules; this module preserves the historical import surface.
"""

from __future__ import annotations

from syncope.infra.adb._scan_engine import scan_jobs
from syncope.infra.adb._scan_jobs import (
    FileFact,
    ScanJob,
    ScanOutcome,
    _JobOutcome,
    build_jobs,
    issue_from_error,
    plan_jobs,
)
from syncope.infra.adb._scan_locations import observe_locations

__all__ = [
    "FileFact",
    "ScanJob",
    "ScanOutcome",
    "_JobOutcome",
    "build_jobs",
    "issue_from_error",
    "observe_locations",
    "plan_jobs",
    "scan_jobs",
]
