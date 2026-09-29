"""Telegram i18n wiring: locale from config, translator per locales/ dir."""
from __future__ import annotations

from pathlib import Path
from typing import Any

from syncope.core.i18n.service import resolve_locale
from syncope.infra.i18n.fluent import FluentTranslator

LOCALES_DIR = Path(__file__).parent / "locales"


def make_translator() -> FluentTranslator:
    return FluentTranslator(LOCALES_DIR)


def t(translator: FluentTranslator, key: str, locale: str | None, args: dict[str, Any] | None = None) -> str:
    return translator.gettext(key, resolve_locale(locale), args)
