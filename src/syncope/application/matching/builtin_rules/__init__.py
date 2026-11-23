"""Built-in indexed matching rules and their deterministic factory."""

from __future__ import annotations

from syncope.application.matching.builtin_rules.fast_hash import FastHashRule
from syncope.application.matching.builtin_rules.filename import FilenameRule
from syncope.application.matching.builtin_rules.full_hash import FullHashRule
from syncope.application.matching.builtin_rules.normalize import (
    levenshtein_similarity,
    normalize_comparison_text,
    normalize_filename,
)
from syncope.application.matching.builtin_rules.tags import TagsRule
from syncope.application.matching.ports import (
    FastHashRuleSpec,
    FilenameRuleSpec,
    FullHashRuleSpec,
    MatchingRuleProtocol,
    MatchingRuleSpec,
    TagsRuleSpec,
)


def build_rules(specs: tuple[MatchingRuleSpec, ...]) -> tuple[MatchingRuleProtocol, ...]:
    """Build rule instances in the given priority order."""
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
