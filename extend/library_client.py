"""Unified library-client facade for Blissful.

Blissful's managers used to construct a Lidarr client directly from the
configuration.  They now receive a single client instance and go through
:class:`LibraryClient`, which normalises the Lidarr API so the managers do
not need to know how the client was built.
"""

import logging
from typing import Any, Dict, List, Optional

from extend.lidarr_client import LidarrClient

logger = logging.getLogger(__name__)


def as_library_client(client: Any) -> Any:
    """Return a :class:`LibraryClient` for *client*.

    Blissful builds the facade once; older call sites (and tests) may pass a
    bare LidarrClient. Wrapping an existing instance keeps them working
    without constructing a client per request.
    """
    if isinstance(client, LibraryClient):
        return client
    if isinstance(client, LidarrClient):
        return LibraryClient(client)
    return client


class LibraryClient:
    """Wrapper around a LidarrClient."""

    def __init__(self, client: Any):
        self.client = client
        self.backend = "lidarr"

    def _lidarr(self) -> LidarrClient:
        return self.client

    # ------------------------------------------------------------------ search
    def search_artists(self, term: str) -> List[Dict[str, Any]]:
        return self._lidarr().search_artist_lidarr(term) or []

    def search_albums(self, term: str) -> List[Dict[str, Any]]:
        # Lidarr's search endpoint is artist-oriented; fall back to an empty
        # result rather than pretending an album search succeeded.
        return []

    # ------------------------------------------------------------------ add
    def add_artist(
        self,
        artist_data: Dict[str, Any],
        monitored: bool = False,
        search_for_missing: bool = False,
    ) -> Dict[str, Any]:
        return self._lidarr().add_artist(
            artist_data,
            monitored=monitored,
            search_for_missing=search_for_missing,
        )

    # ------------------------------------------------------------------ library reads
    def get_album(self, album_id: int) -> Optional[Dict[str, Any]]:
        return self._lidarr().get_album(int(album_id))

    def get_album_by_foreign_id(self, foreign_album_id: str) -> Optional[Dict[str, Any]]:
        return self._lidarr().get_album_by_foreign_id(foreign_album_id)

    def get_album_tracks(self, album_id: int) -> List[Dict[str, Any]]:
        return self._lidarr().get_album_tracks(int(album_id)) or []

    def get_artist(self, artist_id: int) -> Optional[Dict[str, Any]]:
        return self._lidarr().get_artist(int(artist_id))

    def get_artist_by_foreign_id(self, foreign_artist_id: str) -> Optional[Dict[str, Any]]:
        return self._lidarr().get_artist_by_foreign_id(foreign_artist_id)

    # ------------------------------------------------------------------ admin/operations
    def rescan_album(self, album_id: int) -> bool:
        return self._lidarr().rescan_album(int(album_id))

    def get_root_folders(self) -> List[Dict[str, Any]]:
        return self._lidarr().get_root_folders() or []

    def get_quality_profiles(self) -> List[Dict[str, Any]]:
        return self._lidarr().get_quality_profiles() or []

    def get_missing_tracks(self, artist_id: Optional[int] = None) -> List[Dict[str, Any]]:
        return self._lidarr().get_missing_tracks(artist_id) or []

    def get_naming_config(self) -> Optional[Dict[str, Any]]:
        """Return Lidarr's naming format config when available."""
        getter = getattr(self._lidarr(), "get_naming_config", None)
        if not callable(getter):
            return None
        try:
            config = getter()
            return config if isinstance(config, dict) else None
        except Exception as exc:
            logger.debug("Could not fetch Lidarr naming configuration: %s", exc)
            return None

    def test_connection(self) -> Dict[str, Any]:
        return self._lidarr().test_connection()
