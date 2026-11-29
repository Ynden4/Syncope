"""Canonical SHA-256 fingerprints of matching policies and physical scopes."""

from __future__ import annotations

import hashlib
import json
from dataclasses import asdict

from syncope.application.matching.paths import scope_path_key
from syncope.application.matching.ports import MatchingPolicy, MatchingScope


def _digest(payload: object) -> str:
    canonical = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def policy_fingerprint(policy: MatchingPolicy) -> str:
    """Fingerprint effective rules, weights, priorities, threshold, version and limits."""
    return _digest(
        {
            "algorithm_version": policy.algorithm_version,
            "accept_score": policy.accept_score,
            "limits": asdict(policy.limits),
            "rules": [asdict(rule) for rule in policy.rules],
        }
    )


def scope_fingerprint(scope: MatchingScope) -> str:
    """Fingerprint device ids, pair identity and normalized root/excluded keys."""
    return _digest(
        {
            "local_device": scope.local_device_id.value,
            "local_denied": sorted(scope_path_key(scope.local_kind, item) for item in scope.local_denied),
            "local_excluded": sorted(scope_path_key(scope.local_kind, item) for item in scope.local_excluded),
            "local_kind": scope.local_kind.value,
            "local_roots": sorted(scope_path_key(scope.local_kind, item) for item in scope.local_roots),
            "pair_id": scope.pair_id,
            "pair_slot": scope.pair_slot,
            "remote_device": scope.remote_device_id.value,
            "remote_denied": sorted(scope_path_key(scope.remote_kind, item) for item in scope.remote_denied),
            "remote_excluded": sorted(scope_path_key(scope.remote_kind, item) for item in scope.remote_excluded),
            "remote_kind": scope.remote_kind.value,
            "remote_roots": sorted(scope_path_key(scope.remote_kind, item) for item in scope.remote_roots),
            "scope": scope.scope,
        }
    )


__all__ = ["policy_fingerprint", "scope_fingerprint"]
