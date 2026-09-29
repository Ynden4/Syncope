"""Pure locale resolution with fallback. No I/O."""
from __future__ import annotations

DEFAULT_LOCALE = "en"
SUPPORTED_LOCALES = ("en", "ru")


def resolve_locale(requested: str | None) -> str:
    if requested in SUPPORTED_LOCALES:
        return requested
    return DEFAULT_LOCALE


def fallback_chain(locale: str) -> tuple[str, ...]:
    locale = resolve_locale(locale)
    if locale == DEFAULT_LOCALE:
        return (DEFAULT_LOCALE,)
    return (locale, DEFAULT_LOCALE)
