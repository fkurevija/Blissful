import json
import logging
import os
import tempfile
from extend.allowed_roots import DEFAULT_ALLOWED_TARGET_ROOTS, parse_allowed_roots
from extend.config_schema import normalize_config
from pathlib import Path
from typing import Dict, Any, Optional, Union

from extend.state_guard import StateGuard
from extend.cookie_crypto import CookieBox, PREFIX

logger = logging.getLogger(__name__)

# API tokens are credentials; a short token is a configuration error, not a
# usable secret. Keep this aligned with extend/auth.py.
MIN_AUTH_TOKEN_LENGTH = 32
AUTH_TOKEN_MARKERS = ('***KEEP_EXISTING***', '***MASKED***', '***')


class ConfigManager:
    """Manager for application configuration"""
    
    def __init__(self, config_file: str = 'config.json'):
        """
        Initialize configuration manager
        
        Args:
            config_file: Path to configuration file
        """
        self.config_file = Path(config_file)
        # Keys whose runtime value comes from the environment and must never
        # be written back to config.json.
        self._env_keys: set = set()
        # Keys explicitly present in config.json. Used to prefer a persisted
        # setting over an environment fallback (config first, env fallback).
        self._file_keys: set = set()
        # A corrupt config file is quarantined before it is ever overwritten;
        # writes stay blocked until acknowledge() is called.
        self._state_guard = StateGuard()
        self._cookie_box = None
        self.config = self._load_config()
        self._migrate_cookies()
    
    def _load_config(self) -> Dict[str, Any]:
        """
        Load configuration from file
        
        Returns:
            Configuration dictionary
        """
        try:
            defaults = self._get_default_config()
            if self.config_file.exists():
                config, _quarantined = self._state_guard.load(
                    self.config_file, defaults)
                logger.info("Configuration loaded successfully")
                # Remember what the operator actually persisted so a deployment
                # env var can fill in keys that were never saved, but can never
                # override a value that is in config.json.
                self._file_keys = set(config.keys()) if isinstance(config, dict) else set()
                # Merge defaults so upgrades always see newly introduced keys.
                merged = defaults.copy()
                merged.update(config if isinstance(config, dict) else {})
                return normalize_config(self._apply_env_overrides(merged), defaults)[0]
            else:
                # Return default configuration
                logger.info("No config file found, using defaults")
                self._file_keys = set()
                return normalize_config(self._apply_env_overrides(defaults), defaults)[0]
        except Exception as e:
            logger.error(f"Error loading configuration: {e}")
            self._file_keys = set()
            return normalize_config(self._apply_env_overrides(self._get_default_config()),
                                self._get_default_config())[0]

    def _apply_env_overrides(self, config: Dict[str, Any]) -> Dict[str, Any]:
        """Apply deployment secrets/settings supplied through environment variables.

        Environment values win over config.json so secrets never need to be written
        to disk. Only known keys are read.
        """
        env_map = {
            'BLISSFUL_AUTH_TOKEN': 'auth_token',
            'LIDARR_URL': 'lidarr_url',
            'TRACKSEERR_URL': 'trackseerr_url',
            'FEED_TOKEN': 'feed_token',
            'BLISSFUL_ALLOWED_TARGET_ROOTS': 'allowed_target_roots',
            'LIDARR_API_KEY': 'lidarr_api_key',
            'WANTED_SEARCH_ENABLED': 'wanted_search_enabled',
            'STALE_CLEANUP_ENABLED': 'stale_cleanup_enabled',
            'PREFER_BLISSFUL_FOR_STALE': 'prefer_blissful_for_stale',
            'GAPFILL_JOB_TIMEOUT_MINUTES': 'gapfill_job_timeout_minutes',
            'STALE_CLEANUP_REMOVE_FROM_CLIENT': 'stale_cleanup_remove_from_client',
            'WANTED_SEARCH_TIMEOUT_MINUTES': 'wanted_search_timeout_minutes',
            'LIDARR_COMMAND_TIMEOUT_MINUTES': 'lidarr_command_timeout_minutes',
            'PREFER_BLISSFUL_FOR_WANTED': 'prefer_blissful_for_wanted',
            'SPOTIFY_CLIENT_ID': 'spotify_client_id',
            'SPOTIFY_CLIENT_SECRET': 'spotify_client_secret',
            'YOUTUBE_COOKIES': 'youtube_cookies',
            'DISCOGS_TOKEN': 'discogs_token',
            'DISCOGS_CONSUMER_KEY': 'discogs_consumer_key',
            'DISCOGS_CONSUMER_SECRET': 'discogs_consumer_secret',
            'ACOUSTID_API_KEY': 'acoustid_api_key',
            'ACOUSTID_USER_KEY': 'acoustid_user_key',
            'SEARCH_RESULTS_PER_SOURCE': 'search_results_per_source',
            'MUSICBRAINZ_METADATA_ENABLED': 'musicbrainz_metadata_enabled',
            'DISCOGS_METADATA_ENABLED': 'discogs_metadata_enabled',
            'ACOUSTID_VERIFY_ENABLED': 'acoustid_verify_enabled',
            'POT_PROVIDER_URL': 'pot_provider_url',
            'DENO_PATH': 'deno_path',
            'YT_DLP_CONFIG_FILE': 'ytdlp_config_file',
            'META_TRONOME_ENABLED': 'meta_tronome_enabled',
            'META_TRONOME_URL': 'meta_tronome_url',
            'META_TRONOME_URLS': 'meta_tronome_urls',
        }
        bool_keys = {'enable_pot_provider', 'spotify_metadata_enabled',
                     'discogs_metadata_enabled', 'acoustid_verify_enabled',
                     'musicbrainz_metadata_enabled', 'meta_tronome_enabled',
                     'wanted_search_enabled', 'stale_cleanup_enabled',
                     'prefer_blissful_for_stale'}
        int_keys = {'search_results_per_source', 'lidarr_command_timeout_minutes'}
        for env_key, config_key in env_map.items():
            value = os.environ.get(env_key)
            if value is None or value == '':
                continue
            if config_key in bool_keys:
                config[config_key] = value.strip().lower() in ('1', 'true', 'yes', 'on')
            elif config_key in int_keys:
                try:
                    config[config_key] = int(value.strip())
                except ValueError:
                    pass
            elif config_key == 'allowed_target_roots':
                try:
                    config[config_key] = parse_allowed_roots(value)
                except ValueError as exc:
                    logger.critical(
                        'Invalid BLISSFUL_ALLOWED_TARGET_ROOTS: %s', exc)
                    # Leave an explicitly invalid value in place so startup
                    # fails closed instead of silently falling back.
                    config[config_key] = ['']
            else:
                config[config_key] = value
            self._env_keys.add(config_key)
        return config

    def _get_default_config(self) -> Dict[str, Any]:
        """
        Get default configuration
        
        Returns:
            Default configuration dictionary
        """
        return {
            'lidarr_url': '',
            'trackseerr_url': 'http://trackseerr:5250',
            'feed_token': '',
            'lidarr_api_key': '',
            # Library backend used by RequestManager/TrackManager. Persisted so
            # the UI switch survives restarts; BLISSFUL_REQUEST_BACKEND is only
            # a fallback when the key was never saved.
            'library_manager': 'lidarr',
            'trackseerr_user_id': 0,
            'trackseerr_username': '',
            'trackseerr_password': '',
            'ca_bundle': '',
            'output_format': 'mp3',
            'quality': '320k',
            'lidarr_path_mapping': {},
            'allowed_target_roots': list(DEFAULT_ALLOWED_TARGET_ROOTS),
            'microservice_port': 5000,
            'auto_cleanup': True,
            'normalize_audio': False,
            'mono_audio': False,
            'sample_rate': 'original',
            'remove_silence': False,
            'loudness_normalization': False,
            'channels': 'original',
            'embed_metadata': True,
            'embed_thumbnail': True,
            'source_priorities': [
                {'name': 'YouTube Music', 'search': 'music.youtube.com', 'enabled': True},
                {'name': 'SoundCloud', 'search': 'soundcloud.com', 'enabled': True},
                {'name': 'YouTube', 'search': 'youtube.com', 'enabled': True},
                {'name': 'Bandcamp', 'search': 'bandcamp.com', 'enabled': True}
            ],
            # Metadata providers do not serve audio; they only refine search metadata.
            'spotify_metadata_enabled': False,
            'spotify_client_id': '',
            'spotify_client_secret': '',
            # Netscape-format cookies.txt content for YouTube (optional).
            'youtube_cookies': '',
            # Discogs refines the search query; AcoustID verifies downloaded audio.
            'discogs_metadata_enabled': False,
            'discogs_token': '',
            'discogs_consumer_key': '',
            'discogs_consumer_secret': '',
            'musicbrainz_metadata_enabled': False,
            'musicbrainz_user_agent': '',
            # First metadata provider with a match wins.
            'metadata_provider_order': ['spotify', 'discogs', 'musicbrainz', 'acoustid'],
            'acoustid_verify_enabled': False,
            'acoustid_api_key': '',
            'acoustid_user_key': '',
            'acoustid_fpcalc_path': '',
            'acoustid_min_score': 0.75,
            # meta-tronome metadata proxy (opt-in). When enabled AND a URL is
            # set, Blissful sends MusicBrainz/Discogs/AcoustID lookups through
            # the proxy and skips its own local rate limiter (the proxy owns
            # rate limiting). Blank URL falls back to direct calls.
            'meta_tronome_enabled': False,
            'meta_tronome_url': '',
            'meta_tronome_urls': '',
            'meta_tronome_allowed_hosts': '',
            # Optional API token. Off by default; enable when exposing Blissful
            # beyond a trusted LAN/VPN. BLISSFUL_AUTH_TOKEN env wins.
            'auth_token': '',
            # Candidates returned by each searchable source (1-10).
            'search_results_per_source': 3,
            # yt-dlp runtime / PO token provider (Deno + bgutil sidecar).
            'enable_pot_provider': True,
            'pot_provider_url': 'http://blissful-pot:4416',
            'deno_path': '/usr/local/bin/deno',
            'ytdlp_config_file': '',
            'ytdlp_extractor_args': {},
            'ytdlp_js_runtimes': {},
            # Download trust settings.
            'validate_duration': True,
            'max_duration_deviation': 0.20,
            'max_duration_fallback_deviation': 0.25,
            'max_single_track_seconds': 0,  # optional absolute backstop in seconds (0 = off); Lidarr expected duration is the normal guard
            'use_lidarr_naming': True,
            'enable_jobs': True,
            'auto_retry_failed': False,
            'job_retention_days': 7,
            # Wanted search / stale torrent cleanup (opt-in).
            'wanted_search_enabled': False,
            'stale_cleanup_enabled': False,
            'stale_cleanup_interval_hours': 6,
            'stale_cleanup_wait_minutes': 10,
            'prefer_blissful_for_stale': True,
            'gapfill_job_timeout_minutes': 15,
            'stale_cleanup_remove_from_client': True,
            'wanted_search_timeout_minutes': 10,
            'lidarr_command_timeout_minutes': 30,
            'prefer_blissful_for_wanted': True,
            # Request system defaults
            'enable_requests': False,
            'auto_monitor_requests': False,
            'enable_jellyfin': False,
            'jellyfin_url': '',
            'jellyfin_api_key': '',
            'enable_emby': False,
            'emby_url': '',
            'emby_api_key': '',
            'enable_plex': False,
            'plex_url': '',
            'request_default_monitored': False,
            'request_search_missing': False
        }
    
    def get_config(self) -> Dict[str, Any]:
        """
        Get current configuration
        
        Returns:
            Configuration dictionary
        """
        return self.config.copy()
    
    def acknowledge_corrupt_state(self):
        """Explicit operator acknowledgement: allow writes again."""
        return self._state_guard.acknowledge()

    def validate_submission(self, data: Any) -> str | None:
        """Return an error when a submitted config would weaken auth."""
        if not isinstance(data, dict):
            return 'Configuration body must be a JSON object'
        # Reject keys the save path would silently drop: _validate_config
        # copies only known settings, so a brand-new unknown key (e.g. a
        # misspelling of 'trackseerr_username') would otherwise return 200
        # without ever reaching config.json. Keys already known to this
        # instance (defaults, config.json, or env) still pass, so an existing
        # config.json and a GET->POST round-trip keep working.
        unknown = sorted(key for key in data if key not in self.config)
        if unknown:
            return ('Unknown configuration key(s): ' + ', '.join(unknown)
                    + ' - they would not be saved; fix the key name')
        if 'allowed_target_roots' in data:
            try:
                parse_allowed_roots(data['allowed_target_roots'])
            except ValueError as exc:
                return f'allowed_target_roots: {exc}'

        value = data.get('auth_token')
        if value is None or value in AUTH_TOKEN_MARKERS:
            return None
        text = str(value)
        current = str(self.config.get('auth_token') or '')
        if not text.strip():
            # An empty token only stays valid when auth is already disabled;
            # clearing an enabled token is a security downgrade and is
            # rejected. The UI must send the keep-existing marker instead.
            if current:
                return 'auth_token is already set; leave it unchanged or send a new token'
            return None
        if len(text) < MIN_AUTH_TOKEN_LENGTH:
            return f'auth_token must be at least {MIN_AUTH_TOKEN_LENGTH} characters'
        return None

    def _allowed_roots_from_env(self) -> list | None:
        """Return the validated root list from the environment, if set."""
        value = os.environ.get('BLISSFUL_ALLOWED_TARGET_ROOTS')
        if value is None or value == '':
            return None
        try:
            return parse_allowed_roots(value)
        except ValueError as exc:
            logger.critical('Invalid BLISSFUL_ALLOWED_TARGET_ROOTS: %s', exc)
            return ['']

    def _ensure_cookie_box(self, value=None):
        if self._cookie_box is not None:
            return self._cookie_box
        if value is None:
            value = self.config.get("youtube_cookies", "")
        if not value:
            return None
        try:
            self._cookie_box = CookieBox.load(
                self.config_file,
                has_value=True,
                allow_generate=not str(value).startswith(PREFIX),
            )
        except Exception as exc:
            logger.critical("Could not load YouTube cookie key: %s", exc)
            return None
        return self._cookie_box

    def _migrate_cookies(self) -> None:
        """Decrypt existing cookies and persist plaintext ones encrypted."""
        raw = self.config.get("youtube_cookies", "")
        if not isinstance(raw, str) or not raw:
            return
        try:
            box = CookieBox.load(
                self.config_file,
                has_value=True,
                allow_generate=not raw.startswith(PREFIX),
            )
        except Exception as exc:
            logger.critical("Could not load YouTube cookie key: %s", exc)
            # Fail closed: an unreadable/invalid key must not leave
            # plaintext cookies on disk or silently re-key them.
            raise ValueError("Unable to load YouTube cookie key") from exc
        if box is None:
            logger.critical("Encrypted youtube_cookies found without a key; clearing")
            self.config["youtube_cookies"] = ""
            return
        self._cookie_box = box
        if raw.startswith(PREFIX):
            try:
                self.config["youtube_cookies"] = box.decrypt(raw)
            except Exception as exc:
                logger.critical("Could not decrypt youtube_cookies: %s", exc)
                self.config["youtube_cookies"] = ""
            return
        # Plaintext (legacy) value: keep it in memory, write an encrypted
        # copy to disk.
        try:
            self._write_config_disk(self.config, encrypt_cookies=True)
        except Exception as exc:
            logger.error("Could not persist encrypted youtube_cookies: %s", exc)

    def _config_bytes(self, config: Dict[str, Any], *,
                           box: "CookieBox | None" = None,
                           encrypt_cookies: bool = True) -> bytes:
        """Serialize config to disk bytes, optionally encrypting cookies."""
        to_disk = dict(config)
        if encrypt_cookies and (box or self._cookie_box) is not None:
            value = to_disk.get("youtube_cookies", "")
            if value:
                to_disk["youtube_cookies"] = (box or self._cookie_box).encrypt(
                    str(value))
        # Environment-sourced secrets are authoritative at runtime and
        # must never be persisted to disk.
        for key in self._env_keys:
            to_disk.pop(key, None)
        return json.dumps(to_disk, indent=2).encode("utf-8")

    def _write_config_disk(self, config: Dict[str, Any], *,
                           encrypt_cookies: bool = True) -> None:
        """Write config atomically, encrypting cookies when requested."""
        data = self._config_bytes(config,
                                 encrypt_cookies=encrypt_cookies)
        fd, tmp_path = None, None
        # config.json contains API keys, tokens and YouTube cookies. Write
        # atomically and owner-only so a partial write cannot replace a
        # good config and the file cannot be world-readable.
        # The config parent (/app) is often read-only when config.json is
        # bind-mounted into a container; try writable sibling directories
        # before giving up so os.replace stays on one filesystem.
        candidate_dirs = [
            str(self.config_file.parent),
            str(self.config_file.parent / 'downloads'),
        ]
        for candidate in candidate_dirs:
            try:
                fd, tmp_path = tempfile.mkstemp(
                    prefix=self.config_file.name + '.', suffix='.tmp',
                    dir=candidate)
                break
            except OSError:
                fd, tmp_path = None, None
                continue
        if fd is None:
            raise OSError(
                f'Cannot create temp config file next to {self.config_file}')
        try:
            with os.fdopen(fd, "wb") as f:
                f.write(data)
                f.flush()
                os.fsync(f.fileno())
            os.chmod(tmp_path, 0o600)
            try:
                os.replace(tmp_path, self.config_file)
            except OSError:
                # Cross-device link (config.json bind-mounted on a different
                # mount than the temp dir): write config.json directly.
                with open(self.config_file, "wb") as f:
                    f.write(data)
                    f.flush()
                    os.fsync(f.fileno())
                os.chmod(self.config_file, 0o600)
            tmp_path = None
        finally:
            if tmp_path is not None:
                try:
                    os.unlink(tmp_path)
                except FileNotFoundError:
                    pass

    @staticmethod
    def _atomic_write_bytes(path: Path, data: bytes) -> None:
        fd, tmp_path = tempfile.mkstemp(
            prefix=path.name + ".", suffix=".tmp", dir=str(path.parent)
        )
        try:
            with os.fdopen(fd, "wb") as f:
                f.write(data)
                f.flush()
                os.fsync(f.fileno())
            os.chmod(tmp_path, 0o600)
            os.replace(tmp_path, path)
        finally:
            if os.path.exists(tmp_path):
                try:
                    os.unlink(tmp_path)
                except FileNotFoundError:
                    pass

    def rotate_cookie_key(self, new_key: str) -> bool:
        """Re-encrypt stored YouTube cookies with a new Fernet key.

        Returns False without changing either file when the new key is invalid,
        rotation is attempted while BLISSFUL_COOKIE_KEY supplies the key, or
        the write/restore sequence fails. The key file and config are written
        with a backup/restore so a failed config replace cannot leave the
        config encrypted with an unavailable key.
        """
        if not isinstance(new_key, str) or not new_key.strip():
            logger.error("Refusing cookie-key rotation: empty key")
            return False
        try:
            new_box = CookieBox(new_key.strip().encode("ascii"))
        except Exception as exc:
            logger.error("Refusing cookie-key rotation: invalid new key: %s", exc)
            return False

        env_key = os.environ.get("BLISSFUL_COOKIE_KEY", "").strip()
        if env_key:
            logger.error(
                "Refusing cookie-key rotation: BLISSFUL_COOKIE_KEY is set; "
                "rotate the environment secret instead"
            )
            return False

        if self._cookie_box is None:
            logger.error("Refusing cookie-key rotation: no cookie key/cookies loaded")
            return False

        key_path = self.config_file.parent / ".cookies.key"
        try:
            old_key = key_path.read_bytes().strip()
        except FileNotFoundError:
            logger.error("Refusing cookie-key rotation: .cookies.key is missing")
            return False
        try:
            new_config = dict(self.config)
            new_config["youtube_cookies"] = str(
                new_config.get("youtube_cookies", "") or "")
            new_config_bytes = self._config_bytes(
                new_config, box=new_box, encrypt_cookies=True)
        except Exception as exc:
            logger.error("Could not prepare rotated config: %s", exc)
            return False

        # Write the new key first, then the config. If the config replace
        # fails, restore the key so the old config remains readable.
        try:
            self._atomic_write_bytes(key_path, new_key.strip().encode("ascii"))
        except Exception as exc:
            logger.error("Cookie-key rotation failed while writing key: %s", exc)
            return False
        try:
            self._atomic_write_bytes(self.config_file, new_config_bytes)
        except Exception as exc:
            try:
                self._atomic_write_bytes(key_path, old_key)
            except Exception:
                logger.exception("Could not restore .cookies.key after rotation failure")
            logger.error("Cookie-key rotation failed while writing config: %s", exc)
            return False

        self._cookie_box = new_box
        self.config = new_config
        logger.info("Rotated YouTube cookie encryption key")
        # Keep old key/config available for a caller that needs to roll back;
        # they are not written to disk automatically.
        return True

    def save_config(self, config: Dict[str, Any]) -> bool:
        """Save configuration atomically with owner-only permissions."""
        if not self._state_guard.can_write():
            logger.error("Refusing to write %s: corrupt config backup awaiting "
                "explicit acknowledgement at %s",
                self.config_file, self._state_guard.pending)
            return False
        # Reapply the deployment root override so an environment-set root
        # list can never be overwritten by a browser-sent config value.
        env_roots = self._allowed_roots_from_env()
        if env_roots is not None:
            self._env_keys.add('allowed_target_roots')
            config['allowed_target_roots'] = env_roots
        submission_error = self.validate_submission(config)
        if submission_error:
            logger.error("Refusing configuration save: %s", submission_error)
            return False
        try:
            validated_config = self._validate_config(config)

            if validated_config.get('youtube_cookies'):
                if self._ensure_cookie_box(
                        validated_config.get('youtube_cookies')) is None:
                    logger.error(
                        'Refusing save: no YouTube cookie key available')
                    return False
            self._write_config_disk(validated_config)

            # Update in-memory config (env values stay authoritative).
            self.config = validated_config
            # The file now contains every key in validated_config (minus
            # environment-only secrets), so those become persisted values.
            self._file_keys = set(validated_config.keys()) - self._env_keys

            logger.info("Configuration saved successfully")
            return True

        except Exception as e:
            logger.error(f"Error saving configuration: {e}")
            return False

    @staticmethod
    def _is_mask_marker(value):
        """True when a posted value means "keep the existing secret."""
        return isinstance(value, str) and value in (
            "***MASKED***", "***KEEP_EXISTING***", "***")
    
    def _validate_config(self, config: Dict[str, Any]) -> Dict[str, Any]:
        """
        Validate and sanitize configuration
        
        Args:
            config: Configuration dictionary
            
        Returns:
            Validated configuration dictionary
        """
        # Start with current config to preserve values not being updated
        validated = self.config.copy()
        
        # Update with provided values
        if 'lidarr_url' in config:
            validated['lidarr_url'] = str(config['lidarr_url']).rstrip('/')
        
        # Handle API key with special marker to preserve existing
        if 'lidarr_api_key' in config:
            if self._is_mask_marker(config['lidarr_api_key']):
                pass  # keep the existing key (don't change it)
            else:
                # Update with new value (even if empty string)
                validated['lidarr_api_key'] = str(config['lidarr_api_key'])

        # Library backend switch. Unknown values are rejected so a typo can
        # never silently redirect requests to the wrong backend.
        if 'library_manager' in config:
            manager = str(config['library_manager']).strip().lower()
            if manager in ('lidarr', 'trackseerr'):
                validated['library_manager'] = manager

        if 'trackseerr_user_id' in config:
            raw = config['trackseerr_user_id']
            if isinstance(raw, bool):
                user_id = 0
            elif isinstance(raw, int):
                user_id = raw
            else:
                text = str(raw).strip()
                if not text:
                    user_id = 0
                else:
                    try:
                        user_id = int(text)
                    except ValueError:
                        # Trackseerr IDs can be alphanumeric (e.g. local admin).
                        user_id = text
            if isinstance(user_id, int) and user_id >= 0:
                validated['trackseerr_user_id'] = user_id
            elif isinstance(user_id, str) and user_id:
                validated['trackseerr_user_id'] = user_id

        if 'trackseerr_username' in config:
            validated['trackseerr_username'] = str(config['trackseerr_username']).strip()
        if 'trackseerr_password' in config:
            # Passwords may legitimately contain leading/trailing whitespace;
            # preserve them exactly rather than trimming.
            value = config['trackseerr_password']
            if value not in ('***KEEP_EXISTING***', '***MASKED***'):
                validated['trackseerr_password'] = str(value)
        if 'feed_token' in config:
            value = config['feed_token']
            if value not in ('***KEEP_EXISTING***', '***MASKED***'):
                validated['feed_token'] = str(value)
        
        if 'allowed_target_roots' in config:
            try:
                validated['allowed_target_roots'] = parse_allowed_roots(
                    config['allowed_target_roots'])
            except ValueError as exc:
                raise ValueError(f'allowed_target_roots: {exc}') from exc

        if 'output_format' in config:
            format_value = str(config['output_format']).lower()
            if format_value in ['mp3', 'flac', 'wav', 'ogg', 'opus', 'm4a', 'aac']:
                validated['output_format'] = format_value
        
        if 'quality' in config:
            validated['quality'] = str(config['quality'])
        
        if 'lidarr_path_mapping' in config and isinstance(config['lidarr_path_mapping'], dict):
            validated['lidarr_path_mapping'] = config['lidarr_path_mapping']
        
        if 'microservice_port' in config:
            try:
                port = int(config['microservice_port'])
                if 1 <= port <= 65535:
                    validated['microservice_port'] = port
            except (ValueError, TypeError):
                pass
        
        if 'auto_cleanup' in config:
            validated['auto_cleanup'] = bool(config['auto_cleanup'])
        
        if 'normalize_audio' in config:
            validated['normalize_audio'] = bool(config['normalize_audio'])
        
        if 'mono_audio' in config:
            validated['mono_audio'] = bool(config['mono_audio'])
        
        if 'sample_rate' in config:
            validated['sample_rate'] = str(config['sample_rate'])
        
        if 'remove_silence' in config:
            validated['remove_silence'] = bool(config['remove_silence'])
        
        if 'loudness_normalization' in config:
            validated['loudness_normalization'] = bool(config['loudness_normalization'])
        
        if 'channels' in config:
            validated['channels'] = str(config['channels'])
        
        if 'embed_metadata' in config:
            validated['embed_metadata'] = bool(config['embed_metadata'])
        
        if 'embed_thumbnail' in config:
            validated['embed_thumbnail'] = bool(config['embed_thumbnail'])
        
        if 'source_priorities' in config and isinstance(config['source_priorities'], list):
            # Spotify/Discogs/AcoustID are metadata providers, not download
            # sources; drop stale saved entries.
            def _is_metadata_source(source):
                if not isinstance(source, dict):
                    return False
                text = (str(source.get('name', '')) + ' ' +
                        str(source.get('search', ''))).lower()
                return any(k in text for k in
                           ('spotify', 'discog', 'acoustid', 'chromaprint', 'musicbrainz', 'mbid'))

            validated['source_priorities'] = [
                source for source in config['source_priorities']
                if not _is_metadata_source(source)
            ]
        
        # Request system settings
        if 'enable_requests' in config:
            validated['enable_requests'] = bool(config['enable_requests'])
        
        if 'auto_monitor_requests' in config:
            validated['auto_monitor_requests'] = bool(config['auto_monitor_requests'])
        
        if 'enable_jellyfin' in config:
            validated['enable_jellyfin'] = bool(config['enable_jellyfin'])
        
        if 'jellyfin_url' in config:
            validated['jellyfin_url'] = str(config['jellyfin_url']).rstrip('/')
        
        if 'jellyfin_api_key' in config:
            if self._is_mask_marker(config['jellyfin_api_key']):
                pass  # keep the existing key
            else:
                validated['jellyfin_api_key'] = str(config['jellyfin_api_key'])
        
        if 'enable_emby' in config:
            validated['enable_emby'] = bool(config['enable_emby'])
        
        if 'emby_url' in config:
            validated['emby_url'] = str(config['emby_url']).rstrip('/')
        
        if 'emby_api_key' in config:
            if self._is_mask_marker(config['emby_api_key']):
                pass  # keep the existing key
            else:
                validated['emby_api_key'] = str(config['emby_api_key'])
        
        if 'enable_plex' in config:
            validated['enable_plex'] = bool(config['enable_plex'])
        
        if 'plex_url' in config:
            validated['plex_url'] = str(config['plex_url']).rstrip('/')
        
        if 'request_default_monitored' in config:
            validated['request_default_monitored'] = bool(config['request_default_monitored'])
        
        if 'request_search_missing' in config:
            validated['request_search_missing'] = bool(config['request_search_missing'])
        
        # Metadata provider, API token and yt-dlp runtime settings.
        for key in ('spotify_metadata_enabled', 'discogs_metadata_enabled',
                    'acoustid_verify_enabled', 'musicbrainz_metadata_enabled',
                    'enable_pot_provider', 'validate_duration', 'use_lidarr_naming',
                    'enable_jobs', 'auto_retry_failed', 'wanted_search_enabled',
                    'stale_cleanup_enabled', 'prefer_blissful_for_stale',
                    'stale_cleanup_remove_from_client',
                    'prefer_blissful_for_wanted', 'meta_tronome_enabled'):
            if key in config:
                validated[key] = bool(config[key])
        if 'meta_tronome_url' in config:
            validated['meta_tronome_url'] = str(config['meta_tronome_url']).rstrip('/')
        if 'meta_tronome_urls' in config:
            validated['meta_tronome_urls'] = str(config['meta_tronome_urls']).strip()
        if 'trackseerr_url' in config:
            validated['trackseerr_url'] = str(config['trackseerr_url']).rstrip('/')
        for key in ('spotify_client_id', 'spotify_client_secret', 'auth_token',
                    'youtube_cookies', 'feed_token', 'meta_tronome_allowed_hosts',
                    'discogs_token', 'discogs_consumer_key',
                    'discogs_consumer_secret', 'acoustid_api_key',
                    'acoustid_user_key', 'youtube_cookies'):
            if key in config:
                value = config[key]
                if key == 'auth_token' and value in AUTH_TOKEN_MARKERS:
                    continue
                if value in ('***KEEP_EXISTING***', '***MASKED***'):
                    continue
                validated[key] = str(value)
        if 'auth_token' in config:
            value = config['auth_token']
            if value not in ('***KEEP_EXISTING***', '***MASKED***', '***'):
                text = str(value)
                current = str(self.config.get('auth_token') or '')
                if not text.strip():
                    if current:
                        raise ValueError(
                            'auth_token is already set; cannot clear it by saving an empty value'
                        )
                elif len(text) < MIN_AUTH_TOKEN_LENGTH:
                    raise ValueError(
                        f'auth_token must be at least {MIN_AUTH_TOKEN_LENGTH} characters'
                    )
        for key in ('ca_bundle', 'pot_provider_url', 'deno_path', 'ytdlp_config_file',
                    'acoustid_fpcalc_path', 'musicbrainz_user_agent'):
            if key in config:
                validated[key] = str(config[key])
        if 'ytdlp_extractor_args' in config and isinstance(config['ytdlp_extractor_args'], dict):
            validated['ytdlp_extractor_args'] = config['ytdlp_extractor_args']
        if 'ytdlp_js_runtimes' in config and isinstance(config['ytdlp_js_runtimes'], dict):
            validated['ytdlp_js_runtimes'] = config['ytdlp_js_runtimes']
        if 'max_duration_deviation' in config:
            try:
                deviation = float(config['max_duration_deviation'])
                if 0 <= deviation <= 1:
                    validated['max_duration_deviation'] = deviation
            except (ValueError, TypeError):
                pass
        if 'max_duration_fallback_deviation' in config:
            try:
                deviation = float(config['max_duration_fallback_deviation'])
                if 0 <= deviation <= 1:
                    validated['max_duration_fallback_deviation'] = deviation
            except (ValueError, TypeError):
                pass
        if 'max_single_track_seconds' in config:
            try:
                cap = float(config['max_single_track_seconds'])
                if cap >= 0:
                    validated['max_single_track_seconds'] = int(cap)
            except (ValueError, TypeError):
                pass
        if 'metadata_provider_order' in config and isinstance(config['metadata_provider_order'], list):
            known = ('spotify', 'discogs', 'musicbrainz', 'acoustid')
            cleaned = []
            for item in config['metadata_provider_order']:
                name = str(item).strip().lower()
                if name in known and name not in cleaned:
                    cleaned.append(name)
            for name in known:
                if name not in cleaned:
                    cleaned.append(name)
            validated['metadata_provider_order'] = cleaned
        if 'search_results_per_source' in config:
            try:
                depth = int(float(config['search_results_per_source']))
                if 1 <= depth <= 10:
                    validated['search_results_per_source'] = depth
            except (ValueError, TypeError):
                pass
        if 'acoustid_min_score' in config:
            try:
                score = float(config['acoustid_min_score'])
                if 0 <= score <= 1:
                    validated['acoustid_min_score'] = score
            except (ValueError, TypeError):
                pass
        if 'job_retention_days' in config:
            try:
                days = int(config['job_retention_days'])
                if days >= 0:
                    validated['job_retention_days'] = days
            except (ValueError, TypeError):
                pass
        for key, minimum in (('stale_cleanup_interval_hours', 1),
                             ('stale_cleanup_wait_minutes', 1),
                             ('gapfill_job_timeout_minutes', 1),
                             ('wanted_search_timeout_minutes', 1),
                             ('lidarr_command_timeout_minutes', 1)):
            if key in config:
                try:
                    value = int(config[key])
                    if value >= minimum:
                        validated[key] = value
                except (ValueError, TypeError):
                    pass
        
        return validated
    
    def update_setting(self, key: str, value: Any) -> bool:
        """
        Update a single configuration setting
        
        Args:
            key: Setting key
            value: Setting value
            
        Returns:
            True if successful
        """
        try:
            config = self.config.copy()
            config[key] = value
            return self.save_config(config)
        except Exception as e:
            logger.error(f"Error updating setting: {e}")
            return False
    
    def get_setting(self, key: str, default: Any = None) -> Any:
        """
        Get a specific configuration setting
        
        Args:
            key: Setting key
            default: Default value if key not found
            
        Returns:
            Setting value
        """
        return self.config.get(key, default)

    def resolve_library_manager(self) -> str:
        """Return the active library backend.

        A value persisted in config.json wins. ``BLISSFUL_REQUEST_BACKEND`` is
        only a fallback for deployments that have not saved the switch, so an
        environment override can never silently redirect a deployment that has
        already chosen a backend in the UI. Values outside the known backends
        (e.g. typos) are treated as unset and fall through to the default.
        """
        if 'library_manager' in self._file_keys:
            value = str(self.config.get('library_manager') or '').strip().lower()
            if value in ('lidarr', 'trackseerr'):
                return value
        env_value = (os.environ.get('BLISSFUL_REQUEST_BACKEND') or '').strip().lower()
        if env_value in ('lidarr', 'trackseerr'):
            return env_value
        return 'lidarr'

    def resolve_trackseerr_user_id(self) -> Optional[Union[int, str]]:
        """Return the Trackseerr user ID to send with requests.

        The persisted value wins when present; ``BLISSFUL_TRACKSEERR_USER_ID``
        fills in when the setting was never saved (or is zero/unset). Trackseerr
        IDs may be numeric or alphanumeric (local admin accounts), so strings
        are preserved instead of being coerced to int.
        """
        if 'trackseerr_user_id' in self._file_keys:
            raw = self.config.get('trackseerr_user_id')
            if isinstance(raw, str) and raw.strip() and raw.strip() != '0':
                return raw.strip()
            try:
                user_id = int(str(raw)) if raw is not None else 0
            except (TypeError, ValueError):
                user_id = 0
            if user_id > 0:
                return user_id
        env_value = (os.environ.get('BLISSFUL_TRACKSEERR_USER_ID') or '').strip()
        if env_value:
            try:
                return int(env_value)
            except ValueError:
                return env_value
        return None
