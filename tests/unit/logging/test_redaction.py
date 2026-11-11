"""Redaction of explicitly supplied secret values."""

from syncope.logging._redaction import REDACTED, Redactor


def test_redacts_every_non_empty_value() -> None:
    redactor = Redactor(["alpha", "", "beta", "alpha"])
    assert redactor.redact("alpha and beta and gamma") == f"{REDACTED} and {REDACTED} and gamma"


def test_longest_value_is_masked_first_and_not_reprocessed() -> None:
    redactor = Redactor(["abc", "abcdef"])
    assert redactor.redact("abcdef") == REDACTED
    assert redactor.redact("abc xyz") == f"{REDACTED} xyz"


def test_repr_does_not_contain_values() -> None:
    redactor = Redactor(["top-secret"])
    assert "top-secret" not in repr(redactor)
    assert "1" in repr(redactor)


def test_empty_redactor_returns_text_unchanged() -> None:
    assert Redactor([]).redact("plain text") == "plain text"
