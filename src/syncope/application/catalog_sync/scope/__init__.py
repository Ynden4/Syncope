"""Scope-aware snapshot provision, planning and projection."""

from syncope.application.catalog_sync.scope.planner import ScopeSnapshotProvider, plan_scope
from syncope.application.catalog_sync.scope.projection import plan_to_dict
from syncope.application.catalog_sync.scope.resolve import resolve_sync_scope

__all__ = ["ScopeSnapshotProvider", "plan_scope", "plan_to_dict", "resolve_sync_scope"]
