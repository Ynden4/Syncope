"""Shared query validation, without coupling predicates to storage adapters."""

import re

from syncope.exceptions import DomainError


def validate_pattern(pattern: str, error_type: type[DomainError]) -> None:
    """Validate bounded Python-re syntax; adapters must bound execution separately.

    A syntax/length check cannot prevent catastrophic backtracking. Repositories
    must use a bounded worker with a deadline for regex evaluation, not execute
    arbitrary patterns on the event loop or inside SQLite's writer transaction.
    """
    if not pattern or len(pattern) > 512:
        raise error_type("regex pattern must contain 1 to 512 characters")
    try:
        re.compile(pattern)
    except re.error as exc:
        raise error_type(f"invalid Python regex: {exc}") from exc
