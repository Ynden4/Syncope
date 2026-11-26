"""Windows playlist publisher entry point.

The implementation lives beside the checked filesystem operations and only uses
a same-directory staging file plus `os.replace`; there is no copy/overwrite
fallback.
"""

from syncope.infra.fs.playlist_replace import LocalPlaylistPublisher as WindowsPlaylistPublisher

__all__ = ["WindowsPlaylistPublisher"]
