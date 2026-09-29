"""Fluent adapter implementing core.i18n Translator port."""
from __future__ import annotations

from pathlib import Path
from typing import Any


class FluentTranslator:
    """Loads <base>/<locale>/*.ftl per domain. One instance per domain dir."""

    def __init__(self, locales_dir: str | Path) -> None:
        self._base = Path(locales_dir)
        self._bundles: dict[str, Any] = {}

    def _bundle(self, locale: str) -> Any | None:
        if locale in self._bundles:
            return self._bundles[locale]
        try:
            from fluent.runtime import FluentBundle, FluentResource  # type: ignore
        except ImportError:
            return None
        bundle = FluentBundle([locale])
        path = self._base / locale
        if path.is_dir():
            for ftl in sorted(path.glob("*.ftl")):
                bundle.add_resource(FluentResource(ftl.read_text(encoding="utf-8")))
        self._bundles[locale] = bundle
        return bundle

    def gettext(self, key: str, locale: str, args: dict[str, Any] | None = None) -> str:
        from syncope.core.i18n.service import fallback_chain

        for loc in fallback_chain(locale):
            bundle = self._bundle(loc)
            if bundle is None:
                continue
            msg = bundle.get_message(key)
            if msg is None or msg.value is None:
                continue
            return bundle.format_pattern(msg.value, args or {})
        return key
