"""Versioned JSON serialization of application DTOs (ADR-0026).

The package preserves the historical `syncope.application.dto.serialization`
import surface while splitting task, domain and playlist projections.
"""

from __future__ import annotations

from syncope.application.dto.serialization.domain import (
    card_to_dict,
    hash_to_dict,
    location_observation_to_dict,
    root_to_dict,
    track_to_dict,
)
from syncope.application.dto.serialization.playlists import (
    playlist_details_to_dict,
    playlist_entry_to_dict,
    playlist_header_to_dict,
)
from syncope.application.dto.serialization.tasks import (
    _check_version as _check_version,
)
from syncope.application.dto.serialization.tasks import (
    _dt as _dt,
)
from syncope.application.dto.serialization.tasks import (
    _parse_dt as _parse_dt,
)
from syncope.application.dto.serialization.tasks import (
    context_from_dict,
    context_to_dict,
    error_from_dict,
    error_to_dict,
    event_to_dict,
    options_from_dict,
    options_to_dict,
    progress_from_dict,
    progress_to_dict,
    record_to_dict,
    summary_from_dict,
    summary_to_dict,
)

__all__ = [
    "card_to_dict",
    "context_from_dict",
    "context_to_dict",
    "error_from_dict",
    "error_to_dict",
    "event_to_dict",
    "hash_to_dict",
    "location_observation_to_dict",
    "options_from_dict",
    "options_to_dict",
    "playlist_details_to_dict",
    "playlist_entry_to_dict",
    "playlist_header_to_dict",
    "progress_from_dict",
    "progress_to_dict",
    "record_to_dict",
    "root_to_dict",
    "summary_from_dict",
    "summary_to_dict",
    "track_to_dict",
]
