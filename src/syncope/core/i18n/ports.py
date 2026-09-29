"""Port for string translation. Infra provides fluent-based impl."""
from typing import Any, Protocol


class Translator(Protocol):
    def gettext(self, key: str, locale: str, args: dict[str, Any] | None = None) -> str:
        """Return localized string, fallback to default locale, then key."""
        ...
