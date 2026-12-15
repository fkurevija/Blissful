"""Unified library-client facade for Blissful.

Blissful's managers used to construct a Lidarr client directly from the
configuration.  They now receive a single client instance from
``create_request_client()`` and go through :class:`LibraryClient`, which normalises
the Lidarr and Trackseerr APIs so the managers do not need to know which backend
is active.
"""

import logging
from typing import Any, Dict, List, Optional, Union

from extend.lidarr_client import LidarrClient
from extend.trackseerr_client import TrackseerrClient

logger = logging.getLogger(__name__)


def _coerce_trackseerr_id(value: Any) -> Union[int, str]:
    """Coerce a Trackseerr id to int when numeric, else pass it through.

    Trackseerr permits alphanumeric ids (config validation allows string
    user/artist ids), so ``int()`` would raise ValueError on those. Numeric
    ids still become ints; non-numeric ids pass through unchanged.
    """
    try:
        return int(value)
    except (TypeError, ValueError):
        return value


def as_library_client(client: Any,
                      trackseerr_user_id: Optional[Union[int, str]] = None) -> Any:
    """Return a :class:`LibraryClient` for *client*.

    Blissful already builds a facade, but older call sites (and tests) may pass
    a bare LidarrClient/TrackseerrClient. Wrapping an existing instance keeps
    them working without constructing a client per request.
    """
    if isinstance(client, LibraryClient):
        return client
    if isinstance(client, (LidarrClient, TrackseerrClient)):
        return LibraryClient(client, trackseerr_user_id)
    return client


class LibraryClient:
    """Backend-neutral wrapper around LidarrClient or TrackseerrClient."""

    def __init__(self, client: Any, trackseerr_user_id: Optional[Union[int, str]] = None):
        self.client = client
        self.trackseerr_user_id = trackseerr_user_id
        self.backend = "trackseerr" if isinstance(client, TrackseerrClient) else "lidarr"

    def _trackseerr(self) -> TrackseerrClient:
        if self.backend != "trackseerr":
            raise RuntimeError("This operation requires Trackseerr.")
        return self.client

    def _lidarr(self) -> LidarrClient:
        if self.backend != "lidarr":
            raise RuntimeError("This operation requires Lidarr.")
        return self.client

    # ------------------------------------------------------------------ search
    def search_artists(self, term: str) -> List[Dict[str, Any]]:
        if self.backend == "trackseerr":
            return self._trackseerr().search_artists(term) or []
        return self._lidarr().search_artist_lidarr(term) or []

    def search_albums(self, term: str) -> List[Dict[str, Any]]:
        if self.backend == "trackseerr":
            return self._trackseerr().search_albums(term) or []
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
        if self.backend == "lidarr":
            return self._lidarr().add_artist(
                artist_data,
                monitored=monitored,
                search_for_missing=search_for_missing,
            )

        trackseerr = self._trackseerr()
        if not self.trackseerr_user_id:
            return {
                "success": False,
                "error": "Trackseerr user ID is not configured.",
            }

        artist_id = artist_data.get("id")
        foreign_id = artist_data.get("foreignArtistId") or artist_data.get("mbid")
        if artist_id is None and foreign_id:
            try:
                resolved = trackseerr.get_artist_by_foreign_id(str(foreign_id))
                artist_id = resolved.get("id") if isinstance(resolved, dict) else None
            except Exception:
                artist_id = None
        if artist_id is None:
            return {
                "success": False,
                "error": "Trackseerr could not resolve the artist ID.",
            }

        return trackseerr.create_request("discography", [_coerce_trackseerr_id(artist_id)], self.trackseerr_user_id)

    # ------------------------------------------------------------------ library reads
    def get_album(self, album_id: int) -> Optional[Dict[str, Any]]:
        if self.backend == "trackseerr":
            return self._trackseerr().get_album(_coerce_trackseerr_id(album_id))
        return self._lidarr().get_album(int(album_id))

    def get_album_by_foreign_id(self, foreign_album_id: str) -> Optional[Dict[str, Any]]:
        if self.backend == "trackseerr":
            return self._trackseerr().get_album_by_foreign_id(foreign_album_id)
        return self._lidarr().get_album_by_foreign_id(foreign_album_id)

    def get_album_tracks(self, album_id: int) -> List[Dict[str, Any]]:
        if self.backend == "trackseerr":
            return self._trackseerr().get_album_tracks(_coerce_trackseerr_id(album_id)) or []
        return self._lidarr().get_album_tracks(int(album_id)) or []

    def get_artist(self, artist_id: int) -> Optional[Dict[str, Any]]:
        if self.backend == "trackseerr":
            return self._trackseerr().get_artist(_coerce_trackseerr_id(artist_id))
        return self._lidarr().get_artist(int(artist_id))

    def get_artist_by_foreign_id(self, foreign_artist_id: str) -> Optional[Dict[str, Any]]:
        if self.backend == "trackseerr":
            return self._trackseerr().get_artist_by_foreign_id(foreign_artist_id)
        return self._lidarr().get_artist_by_foreign_id(foreign_artist_id)

    # ------------------------------------------------------------------ admin/operations
    def rescan_album(self, album_id: int) -> bool:
        if self.backend == "trackseerr":
            # Trackseerr has no album-rescan command in this API surface.
            logger.warning("Trackseerr does not support album rescans; skipping.")
            return False
        return self._lidarr().rescan_album(int(album_id))

    def get_root_folders(self) -> List[Dict[str, Any]]:
        if self.backend == "trackseerr":
            return self._trackseerr().get_root_folders() or []
        return self._lidarr().get_root_folders() or []

    def get_quality_profiles(self) -> List[Dict[str, Any]]:
        if self.backend == "trackseerr":
            return self._trackseerr().get_quality_profiles() or []
        return self._lidarr().get_quality_profiles() or []

    def get_missing_tracks(self, artist_id: Optional[int] = None) -> List[Dict[str, Any]]:
        if self.backend == "trackseerr":
            data = self._trackseerr().get_missing_tracks()
            if isinstance(data, dict):
                # Trackseerr's /api/missing/json may wrap the list; accept the
                # common envelopes so callers always get a list.
                for key in ('tracks', 'missing', 'items', 'records', 'data'):
                    value = data.get(key)
                    if isinstance(value, list):
                        return value
                return []
            return data or []
        return self._lidarr().get_missing_tracks(artist_id) or []

    def get_naming_config(self) -> Optional[Dict[str, Any]]:
        """Return Lidarr's naming format config when Lidarr is active.

        TrackManager uses this to keep downloaded filenames in Lidarr's format.
        Trackseerr has no equivalent endpoint in the current API surface, so it
        returns None and the caller falls back to default track naming.
        """
        if self.backend != "lidarr":
            return None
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
        if self.backend == "trackseerr":
            return self._trackseerr().test_connection()
        return self._lidarr().test_connection()