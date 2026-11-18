"""Platform-aware lexical keys for device locations (ADR-0004, ADR-0020).

The implementation lives in the domain so catalog reconciliation and
persistence use exactly the same physical key (ADR-0027).
"""

from syncope.domain.paths.models import (
    POSIX,
    WINDOWS,
    LocationKeys,
    location_keys,
    location_keys_from_raw,
    platform_for,
)

__all__ = ["POSIX", "WINDOWS", "LocationKeys", "location_keys", "location_keys_from_raw", "platform_for"]
