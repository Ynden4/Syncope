"""Errors in lexical paths and device mappings."""

from syncope.exceptions import DomainError


class InvalidPathError(DomainError):
    """A path is unsafe, ambiguous or not representable on the destination."""
