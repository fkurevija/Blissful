"""
Request System Manager for Blissful
Handles music request configuration, artist search, and adding artists
"""

import logging

from extend.library_client import as_library_client

logger = logging.getLogger(__name__)


class RequestManager:
    """Manages music request system functionality"""

    def __init__(self, config_manager, client):
        self.config_manager = config_manager
        # A LibraryClient facade (Lidarr or Trackseerr). Accepting a bare
        # LidarrClient/TrackseerrClient keeps older call sites working; the
        # facade is built once, never per request.
        self.client = as_library_client(
            client, self._trackseerr_user_id()
        )

    def _trackseerr_user_id(self):
        resolver = getattr(self.config_manager, 'resolve_trackseerr_user_id', None)
        if callable(resolver):
            return resolver()
        return self.config_manager.get_setting('trackseerr_user_id') or None

    def _backend(self) -> str:
        return getattr(self.client, 'backend', 'lidarr')

    def _require_backend(self):
        """Return (config, None) or (None, error) for the active backend."""
        config = self.config_manager.get_config()
        if self._backend() == 'trackseerr':
            if not config.get('trackseerr_url'):
                return None, 'Trackseerr not configured'
        elif not config.get('lidarr_url') or not config.get('lidarr_api_key'):
            return None, 'Lidarr not configured'
        return config, None

    def get_request_config(self):
        """
        Get request system configuration (which auth methods are enabled)

        Returns:
            dict: Request configuration with enabled auth methods
        """
        try:
            config = self.config_manager.get_config()

            return {
                'success': True,
                'enabled': config.get('enable_requests', False),
                'library_manager': self._backend(),
                'jellyfin': {
                    'enabled': config.get('enable_jellyfin', False),
                    'url': config.get('jellyfin_url', '')
                },
                'emby': {
                    'enabled': config.get('enable_emby', False),
                    'url': config.get('emby_url', '')
                },
                'plex': {
                    'enabled': config.get('enable_plex', False)
                }
            }
        except Exception as e:
            logger.error(f"Error getting request config: {e}")
            return {
                'success': False,
                'error': str(e)
            }

    def search_artists(self, search_term):
        """
        Search for artists via the active library backend

        Args:
            search_term: Artist name to search for

        Returns:
            dict: Search results with artist data
        """
        try:
            if not search_term:
                return {
                    'success': False,
                    'error': 'Search term required'
                }

            _config, error = self._require_backend()
            if error:
                return {'success': False, 'error': error}

            results = self.client.search_artists(search_term) or []

            return {
                'success': True,
                'results': results,
                'total': len(results)
            }

        except Exception as e:
            logger.error(f"Error searching artists: {e}", exc_info=True)
            return {
                'success': False,
                'error': str(e)
            }

    def add_artist_request(self, artist_data, username='Anonymous', monitored=False):
        """
        Add an artist to the library (unmonitored by default for requests)

        Args:
            artist_data: Artist information from search
            username: Username of person making request
            monitored: Whether to monitor the artist (default: False for requests)

        Returns:
            dict: Result of adding artist
        """
        try:
            if not artist_data:
                return {
                    'success': False,
                    'error': 'Artist data required'
                }

            _config, error = self._require_backend()
            if error:
                return {'success': False, 'error': error}

            result = self.client.add_artist(
                artist_data,
                monitored=monitored,
                search_for_missing=False,
            )

            if result.get('success'):
                logger.info(f"Artist requested by {username}: {result.get('artist_name')}")

            return result

        except Exception as e:
            logger.error(f"Error adding artist request: {e}", exc_info=True)
            return {
                'success': False,
                'error': str(e)
            }