import requests
import logging
import os
from typing import Any, Dict, List, Optional, Union

logger = logging.getLogger(__name__)


class TrackseerClient:
    """Client for interacting with Trackseer API"""

    def __init__(self, url: str, feed_token: str = "",
                 username: str = "", password: str = ""):
        """
        Initialize Trackseer client

        Args:
            url: Trackseer base URL (e.g., http://trackseerr:5250)
            feed_token: Trackseer feed token (optional, for webhook/feeds)
            username: Trackseerr username (optional, for login/session)
            password: Trackseerr password (optional, for login/session)
        """
        self.url = url.rstrip('/')
        self.feed_token = feed_token
        self.username = username
        self.password = password
        self.session = requests.Session()
        self.headers = {
            'Content-Type': 'application/json',
        }
        if feed_token:
            self.headers['X-Api-Key'] = feed_token

    def login(self, username: Optional[str] = None,
              password: Optional[str] = None) -> Dict[str, Any]:
        """
        Log in to Trackseerr and store the session cookie.

        Returns:
            Dict with success status and the logged-in user (including its ID)
        """
        username = (username or self.username or '').strip()
        password = self.password if password is None else password
        if not username or not password:
            return {'success': False,
                    'error': 'Trackseerr username and password are required'}

        try:
            response = self.session.post(
                f"{self.url}/api/auth/local/login",
                json={'username': username, 'password': password},
                timeout=15,
            )
            if response.status_code == 200:
                data = response.json()
                user = data.get('user') or {}
                if data.get('mfa_enrollment_required'):
                    return {'success': False,
                            'error': 'Trackseerr requires a TOTP/recovery code; Blissful does not support 2FA yet',
                            'mfa_required': True}
                self._logged_in = True
                return {
                    'success': True,
                    'message': f"Logged in as {user.get('username', username)}",
                    'user': user,
                }
            if response.status_code == 401:
                return {'success': False,
                        'error': 'Invalid Trackseerr username or password'}
            if response.status_code in (400, 428):
                return {'success': False,
                        'error': 'Trackseerr login requires a TOTP/recovery code'}
            return {'success': False,
                    'error': f'Trackseerr login failed with status code: {response.status_code}'}
        except requests.exceptions.ConnectionError:
            return {'success': False,
                    'error': 'Could not connect to Trackseer. Please check the URL.'}
        except Exception as e:
            logger.error(f"Error logging in to Trackseer: {e}")
            return {'success': False, 'error': str(e)}

    def test_connection(self) -> Dict[str, Any]:
        """
        Test connection to Trackseer

        Returns:
            Dict with success status and message
        """
        try:
            response = self.session.get(
                f"{self.url}/api/system/status",
                headers=self.headers,
                timeout=10
            )

            if response.status_code == 200:
                data = response.json()
                return {
                    'success': True,
                    'message': f"Connected to Trackseer v{data.get('version', 'unknown')}",
                    'version': data.get('version')
                }
            elif response.status_code == 401:
                return {
                    'success': False,
                    'error': 'Invalid feed token'
                }
            else:
                return {
                    'success': False,
                    'error': f'Connection failed with status code: {response.status_code}'
                }
        except requests.exceptions.ConnectionError:
            return {
                'success': False,
                'error': 'Could not connect to Trackseer. Please check the URL.'
            }
        except Exception as e:
            logger.error(f"Error testing Trackseer connection: {e}")
            return {
                'success': False,
                'error': str(e)
            }

    def _headers(self) -> Dict[str, str]:
        """Get headers for Trackseer API requests"""
        headers = {
            'Content-Type': 'application/json',
            'Accept': 'application/json'
        }
        if self.feed_token:
            headers['X-Api-Key'] = self.feed_token
        return headers

    def _get(self, path: str, params: Optional[Dict[str, str]] = None) -> Any:
        """Make GET request to Trackseer API"""
        url = f"{self.url}{path}"
        response = self.session.get(url, headers=self._headers(), params=params, timeout=10)
        response.raise_for_status()
        return response.json()

    def _post(self, path: str, json_data: Optional[Dict[str, Any]] = None) -> Any:
        """Make POST request to Trackseer API"""
        url = f"{self.url}{path}"
        response = self.session.post(url, headers=self._headers(), json=json_data, timeout=10)
        response.raise_for_status()
        return response.json()

    def _post_sync(self, path: str, payload: Optional[Dict[str, Any]] = None) -> Any:
        """Make POST request to Trackseer sync webhook"""
        url = f"{self.url}{path}"
        response = self.session.post(url, headers=self._headers(), json=payload, timeout=10)
        response.raise_for_status()
        return response.json()

    # Search endpoints
    def search_artists(self, q: str) -> List[Dict]:
        """Search for artists by query"""
        return self._get("/api/search/artist", params={"q": q})

    def search_albums(self, q: str) -> List[Dict]:
        """Search for albums by query"""
        return self._get("/api/search/album", params={"q": q})

    def search_tracks(self, q: str) -> List[Dict]:
        """Search for tracks by query"""
        return self._get("/api/search/track", params={"q": q})

    def search_all(self, q: str) -> Dict:
        """Search all (artists, albums, tracks)"""
        return self._get("/api/search", params={"q": q})

    # Library endpoints
    def get_artist(self, artist_id: int) -> Dict:
        """Get artist by ID"""
        return self._get(f"/api/library/artist/{artist_id}")

    def get_album(self, album_id: int) -> Dict:
        """Get album by ID"""
        return self._get(f"/api/library/album/{album_id}")

    def get_track(self, track_id: int) -> Dict:
        """Get track by ID"""
        return self._get(f"/api/library/track/{track_id}")

    def get_artist_by_foreign_id(self, foreign_artist_id: str) -> Dict:
        """Get artist by foreign artist ID (MusicBrainz ID)"""
        return self._get(f"/api/library/artist/foreign/{foreign_artist_id}")

    def get_album_by_foreign_id(self, foreign_album_id: str) -> Dict:
        """Get album by foreign album ID"""
        return self._get(f"/api/library/album/foreign/{foreign_album_id}")

    def get_track_by_foreign_id(self, foreign_track_id: str) -> Dict:
        """Get track by foreign track ID"""
        return self._get(f"/api/library/track/foreign/{foreign_track_id}")

    # Request endpoints
    def create_request(self, request_type: str, ids: List[int], user_id: Union[int, str]) -> Dict:
        """
        Create a new request

        Args:
            request_type: 'track' | 'album' | 'discography'
            ids: List of track/album/artist IDs
            user_id: User ID making the request

        Returns:
            Dict with request info
        """
        payload = {
            "type": request_type,
            "ids": ids,
            "userId": user_id
        }
        return self._post("/api/requests", payload)

    def get_requests(self, state: Optional[str] = None) -> List[Dict]:
        """Get requests, optionally filtered by state"""
        params = {"state": state} if state else None
        return self._get("/api/requests", params=params)

    def get_request(self, request_id: int) -> Dict:
        """Get request by ID"""
        return self._get(f"/api/requests/{request_id}")

    def approve_request(self, request_id: int) -> Dict:
        """Approve a request"""
        return self._post(f"/api/requests/{request_id}/approve")

    def deny_request(self, request_id: int) -> Dict:
        """Deny a request"""
        return self._post(f"/api/requests/{request_id}/deny")

    # Library endpoints
    def get_library_artists(self) -> List[Dict]:
        """Get all artists in library"""
        return self._get("/api/library/artists")

    def get_library_albums(self) -> List[Dict]:
        """Get all albums in library"""
        return self._get("/api/library/albums")

    def get_library_albums_paginated(self, limit=1000, max_pages=200):
        """Fetch all library albums, following Trackseerr's limit/offset paging.

        The album endpoint ignores ``page``/``pageSize`` and defaults to 100
        items per page, so the first page can contain albums with no ``path``
        while later pages contain the actual root folders.  Loop until a short
        page or a page of known IDs, with a hard cap so a malformed API cannot
        spin forever.
        """
        albums = []
        seen = set()
        offset = 0
        for _ in range(max_pages):
            data = self._get("/api/library/albums",
                             params={"limit": limit, "offset": offset})
            if isinstance(data, dict):
                items = data.get("albums") or data.get("data") or data.get("items") or []
            else:
                items = data or []
            if not isinstance(items, list):
                items = []
            new_items = [a for a in items
                         if isinstance(a, dict) and a.get("id") not in seen]
            if not new_items:
                break
            albums.extend(new_items)
            seen.update(a.get("id") for a in new_items)
            offset += len(items)
            if len(items) < limit:
                break
        return albums

    def get_library_tracks(self) -> List[Dict]:
        """Get all tracks in library"""
        return self._get("/api/library/tracks")

    def get_album_tracks(self, album_id: int) -> List[Dict]:
        """Get tracks for an album"""
        return self._get(f"/api/library/album/{album_id}/tracks")

    def get_artist_albums(self, artist_id: int) -> List[Dict]:
        """Get albums by artist"""
        return self._get(f"/api/library/artist/{artist_id}/albums")

    # Playlist endpoints
    def import_playlist(self, source: str, identifier: str, user_id: Union[int, str]) -> Dict:
        """
        Import a playlist from external source

        Args:
            source: 'spotify' | 'deezer' | 'youtubeMusic' | 'lastfm' | 'listenbrainz' | 'csv' | 'rss' | 'text'
            identifier: Playlist URL/ID/identifier
            user_id: User ID requesting the import
        """
        payload = {
            "source": source,
            "identifier": identifier,
            "userId": user_id
        }
        return self._post("/api/playlists/import", payload)

    def get_missing_tracks(self, fmt: str = "json") -> Dict:
        """Get missing tracks in various formats (json, csv, rss, text)"""
        return self._get(f"/api/missing/{fmt}")

    # Sync webhook (for Lidarr mode)
    def sync_webhook(self, payload: Dict) -> Dict:
        """Handle Lidarr webhook sync"""
        return self._post_sync("/api/sync/webhook", payload)

    # Quality profiles
    def get_quality_profiles(self) -> List[Dict]:
        return self._get("/api/quality-profiles")

    def get_quality_profile(self, profile_id: int) -> Dict:
        return self._get(f"/api/quality-profiles/{profile_id}")

    # Root folders
    def get_root_folders(self) -> List[Dict]:
        return self._get("/api/root-folders")

    # Sync webhook endpoint for Lidarr mode
    def sync_webhook(self, payload: Dict) -> Dict:
        """Handle Lidarr webhook sync (download/upgrade events)"""
        return self._post_sync("/api/sync/webhook", payload)


def _config_dict(config_manager) -> Dict[str, Any]:
    """Read the effective config, or an empty mapping when unavailable."""
    if config_manager is None:
        return {}
    try:
        return config_manager.get_config() or {}
    except Exception:
        return {}


def create_trackseer_client(
    url: Optional[str] = None,
    feed_token: Optional[str] = None,
    username: Optional[str] = None,
    password: Optional[str] = None,
    config_manager=None,
) -> TrackseerClient:
    """Factory function to create TrackseerClient from config/environment.

    Explicit arguments win, then the persisted config, then the environment,
    then the Docker service default.
    """
    cfg = _config_dict(config_manager)
    if url is None:
        url = cfg.get('trackseer_url') or os.environ.get('TRACKSEER_URL') \
            or 'http://trackseerr:5250'
    if feed_token is None:
        feed_token = cfg.get('feed_token') or os.environ.get('FEED_TOKEN') or ''
    if username is None:
        username = cfg.get('trackseer_username') or os.environ.get('TRACKSEER_USERNAME') or ''
    if password is None:
        password = cfg.get('trackseer_password') or os.environ.get('TRACKSEER_PASSWORD') or ''
    return TrackseerClient(url, feed_token, username, password)


def create_lidarr_client(
    url: Optional[str] = None,
    api_key: Optional[str] = None,
    config_manager=None,
):
    """Factory function to create LidarrClient from config/environment.

    Explicit arguments win, then the persisted config, then the environment.
    """
    from extend.lidarr_client import LidarrClient
    cfg = _config_dict(config_manager)
    if url is None:
        url = cfg.get('lidarr_url') or os.environ.get('LIDARR_URL') \
            or 'http://lidarr:8686'
    if api_key is None:
        api_key = cfg.get('lidarr_api_key') or os.environ.get('LIDARR_API_KEY') or ''
    return LidarrClient(url, api_key)


def _env_request_backend() -> str:
    """Return BLISSFUL_REQUEST_BACKEND when it names a known backend."""
    value = (os.environ.get('BLISSFUL_REQUEST_BACKEND') or '').strip().lower()
    return value if value in ('lidarr', 'trackseer') else 'lidarr'


def _resolve_trackseer(config_manager, use_trackseer: Optional[bool]) -> bool:
    """Choose Trackseer mode: explicit arg, persisted config, then env."""
    if use_trackseer is not None:
        return bool(use_trackseer)
    if config_manager is not None and hasattr(config_manager, 'resolve_library_manager'):
        return config_manager.resolve_library_manager() == 'trackseer'
    return _env_request_backend() == 'trackseer'


def create_request_client(config_manager=None,
                         use_trackseer: Optional[bool] = None):
    """Factory function to create the configured request client.

    Pass the :class:`~extend.config_manager.ConfigManager` to honor the
    persisted ``library_manager`` switch (config first, with
    ``BLISSFUL_REQUEST_BACKEND`` as a fallback). Without a config manager the
    environment is used, which keeps existing callers working.
    """
    if _resolve_trackseer(config_manager, use_trackseer):
        return create_trackseer_client(config_manager=config_manager)
    return create_lidarr_client(config_manager=config_manager)