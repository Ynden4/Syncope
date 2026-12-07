"""Built-in indexed matching rules and their deterministic factory."""

from __future__ import annotations

import importlib
from typing import Any

from syncope.application.matching.ports import (
    FastHashRuleSpec,
    FilenameRuleSpec,
    FullHashRuleSpec,
    MatchingRuleProtocol,
    MatchingRuleSpec,
    TagsRuleSpec,
)

_BY_MODULE: dict[str, tuple[str, ...]] = {
    "fast_hash": ("FastHashRule",),
    "filename": ("FilenameRule",),
    "full_hash": ("FullHashRule",),
    "normalize": ("levenshtein_similarity", "normalize_comparison_text", "normalize_filename"),
    "tags": ("TagsRule",),
}

_LAZY_EXPORTS: dict[str, str] = {name: f"{__name__}.{module}" for module, names in _BY_MODULE.items() for name in names}


def build_rules(specs: tuple[MatchingRuleSpec, ...]) -> tuple[MatchingRuleProtocol, ...]:
    """Build rule instances in the given priority order."""
    from syncope.application.matching.builtin_rules.fast_hash import FastHashRule
    from syncope.application.matching.builtin_rules.filename import FilenameRule
    from syncope.application.matching.builtin_rules.full_hash import FullHashRule
    from syncope.application.matching.builtin_rules.tags import TagsRule

    rules: list[MatchingRuleProtocol] = []
    for spec in specs:
        if isinstance(spec, TagsRuleSpec):
            rules.append(TagsRule(spec))
        elif isinstance(spec, FilenameRuleSpec):
            rules.append(FilenameRule(spec))
        elif isinstance(spec, FastHashRuleSpec):
            rules.append(FastHashRule(spec))
        elif isinstance(spec, FullHashRuleSpec):
            rules.append(FullHashRule(spec))
        else:
            raise AssertionError(f"unsupported matching rule spec: {type(spec).__name__}")
    return tuple(rules)


def __getattr__(name: str) -> Any:
    module_name = _LAZY_EXPORTS.get(name)
    if module_name is None:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    value = getattr(importlib.import_module(module_name), name)
    globals()[name] = value
    return value


__all__ = [
    "FastHashRule",
    "FilenameRule",
    "FullHashRule",
    "TagsRule",
    "build_rules",
    "levenshtein_similarity",
    "normalize_comparison_text",
    "normalize_filename",
]
