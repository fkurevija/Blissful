import yt_dlp
import os
import tempfile
import json
import threading
import logging
import re
import shutil
import time
from pathlib import Path
from typing import Dict, Optional, Any, Sequence
import subprocess

try:
    from .allowed_roots import DEFAULT_ALLOWED_TARGET_ROOTS, parse_allowed_roots
except ImportError:  # pragma: no cover - standalone module import
    from extend.allowed_roots import DEFAULT_ALLOWED_TARGET_ROOTS, parse_allowed_roots

try:
    from .cookie_crypto import CookieBox
except ImportError:  # pragma: no cover - standalone module import
    from extend.cookie_crypto import CookieBox

try:
    from .bandcamp_resolver import BandcampResolver
except (ImportError, ValueError):  # pragma: no cover - standalone module import
    try:
        from bandcamp_resolver import BandcampResolver
    except ImportError:
        BandcampResolver = None

logger = logging.getLogger(__name__)


class _ProgressLogger:
    """Forward yt-dlp logs and surface search-candidate progress."""

    _ITEM = re.compile(r'Downloading item (\d+) of (\d+)', re.I)

    def __init__(self, sink, base=None):
        self._sink = sink
        self._base = base or logger

    def _emit(self, level, message, *args, **kwargs):
        getattr(self._base, level)(message, *args, **kwargs)
        match = self._ITEM.search(str(message))
        if match:
            try:
                self._sink(candidate_index=int(match.group(1)),
                           candidate_total=int(match.group(2)))
            except Exception:
                pass

    def debug(self, message, *args, **kwargs):
        self._emit('debug', message, *args, **kwargs)

    def info(self, message, *args, **kwargs):
        self._emit('info', message, *args, **kwargs)

    def warning(self, message, *args, **kwargs):
        self._emit('warning', message, *args, **kwargs)

    def error(self, message, *args, **kwargs):
        self._emit('error', message, *args, **kwargs)


try:
    from . import youtube_login
except (ImportError, ValueError):  # pragma: no cover - standalone import
    youtube_login = None

# Live download progress for the Wanted tab. One worker processes jobs, so a
# single snapshot is enough; reads from the web thread are guarded.
# Keyed by job id: concurrent workers must not reset each other's attempts.
DOWNLOAD_PROGRESS = {}
_DOWNLOAD_PROGRESS_LOCK = threading.Lock()
PROGRESS_CONTEXT = threading.local()

# Stale progress snapshots are evicted on next access so a long-running
# worker cannot leak memory through ever-growing job keys (issue #6).
_DOWNLOAD_PROGRESS_TTL_SECONDS = 60 * 60          # 1 hour
_DOWNLOAD_PROGRESS_MAX_ENTRIES = 200              # hard backstop


def _evict_stale_progress(now: Optional[float] = None) -> None:
    """Drop DOWNLOAD_PROGRESS entries older than the TTL (caller holds lock)."""
    if now is None:
        now = time.time()
    cutoff = now - _DOWNLOAD_PROGRESS_TTL_SECONDS
    stale = [key for key, snapshot in DOWNLOAD_PROGRESS.items()
             if not isinstance(snapshot, dict)
             or snapshot.get('updated_at', 0) < cutoff]
    for key in stale:
        DOWNLOAD_PROGRESS.pop(key, None)
    if len(DOWNLOAD_PROGRESS) > _DOWNLOAD_PROGRESS_MAX_ENTRIES:
        excess = len(DOWNLOAD_PROGRESS) - _DOWNLOAD_PROGRESS_MAX_ENTRIES
        for key, _ in sorted(DOWNLOAD_PROGRESS.items(),
                             key=lambda item: item[1].get('updated_at', 0))[:excess]:
            DOWNLOAD_PROGRESS.pop(key, None)

_DEFAULT_POT_URL = 'http://blissful-pot:4416'
_DEFAULT_DENO_PATH = '/usr/local/bin/deno'
_IMAGE_SUFFIXES = ('.jpg', '.jpeg', '.png', '.webp', '.avif', '.gif')



class DownloadManager:
    """Manager for downloading tracks using yt-dlp"""

    def __init__(
        self,
        download_dir: str = 'downloads',
        config_manager: Any = None,
        spotify_client: Any = None,
        discogs_client: Any = None,
        acoustid_client: Any = None,
        musicbrainz_client: Any = None,
        allowed_target_roots: Optional[Sequence[str]] = None,
    ):
        """
        Initialize download manager.

        Args:
            download_dir: Directory to store downloaded files
            config_manager: Optional ConfigManager-compatible object/dict
            spotify_client: Optional metadata-only SpotifyClient
            discogs_client: Optional metadata-only DiscogsClient (query refinement)
            acoustid_client: Optional AcoustIDClient (post-download verification)
            musicbrainz_client: Optional MusicBrainzClient (query refinement)
        """
        self.download_dir = Path(download_dir)
        self.download_dir.mkdir(parents=True, exist_ok=True)
        if allowed_target_roots is None:
            roots = DEFAULT_ALLOWED_TARGET_ROOTS
        else:
            roots = parse_allowed_roots(allowed_target_roots)
        self.allowed_target_roots = tuple(roots)

        # Temporary directory for downloads
        self.temp_dir = self.download_dir / 'temp'
        self.temp_dir.mkdir(parents=True, exist_ok=True)

        self.config_manager = config_manager
        self.spotify_client = spotify_client
        self.discogs_client = discogs_client
        self.acoustid_client = acoustid_client
        self.musicbrainz_client = musicbrainz_client

    # ------------------------------------------------------------------
    # Configuration helpers
    # ------------------------------------------------------------------
    def _cfg(self, key: str, default: Any = None) -> Any:
        """Read a setting from a ConfigManager, dict, or plain object."""
        cm = self.config_manager
        if cm is None:
            return default
        try:
            if hasattr(cm, 'get_setting') and callable(cm.get_setting):
                value = cm.get_setting(key, default)
            elif isinstance(cm, dict):
                value = cm.get(key, default)
            elif hasattr(cm, 'get_config') and callable(cm.get_config):
                value = (cm.get_config() or {}).get(key, default)
            else:
                value = getattr(cm, key, default)
        except Exception:
            return default
        return default if value is None else value

    def _setting(self, key: str, env_names, default: str) -> str:
        """Resolve a setting with environment variables taking precedence."""
        for env_name in env_names:
            value = os.environ.get(env_name)
            if value is not None and str(value).strip():
                return str(value).strip()
        value = self._cfg(key, None)
        if value is not None and str(value).strip():
            return str(value).strip()
        return default

    @staticmethod
    def _as_bool(value: Any, default: bool = True) -> bool:
        if value is None:
            return default
        if isinstance(value, bool):
            return value
        text = str(value).strip().lower()
        if text in ('false', '0', 'no', 'off', ''):
            return False
        if text in ('true', '1', 'yes', 'on'):
            return True
        return default

    @staticmethod
    def _parse_js_runtimes(raw: Any) -> Optional[Dict]:
        """Parse YT_DLP_JS_RUNTIMES (JSON object or 'deno:/x,node' list)."""
        if raw is None:
            return None
        text = str(raw).strip()
        if not text:
            return None
        result: Dict[str, Dict] = {}

        if text.startswith('{'):
            data = None
            try:
                data = json.loads(text)
            except (ValueError, TypeError):
                pass
            if isinstance(data, dict):
                for name, value in data.items():
                    name = str(name).strip()
                    if not name:
                        continue
                    if isinstance(value, dict):
                        result[name] = dict(value)
                    elif isinstance(value, str) and value.strip():
                        result[name] = {'path': value.strip()}
                    else:
                        result[name] = {}
                return result or None

        for token in text.split(','):
            token = token.strip()
            if not token:
                continue
            if ':' in token:
                name, path = token.split(':', 1)
                name, path = name.strip(), path.strip()
                if not name:
                    continue
                result[name] = {'path': path} if path else {}
            else:
                result[token] = {}
        return result or None

    # ------------------------------------------------------------------
    # yt-dlp option construction
    # ------------------------------------------------------------------
    def _resolve_codec(self) -> str:
        """Resolve the output audio codec, validated against the supported set."""
        codec = str(self._cfg('output_format', 'mp3') or 'mp3').strip().lower().lstrip('.')
        if codec not in ('mp3', 'flac', 'wav', 'ogg', 'opus', 'm4a', 'aac', 'best'):
            codec = 'mp3'
        return codec

    def _resolve_quality(self) -> str:
        """Resolve the FFmpeg audio quality (kbps), defaulting to 320k."""
        quality_raw = str(self._cfg('quality', '320') or '320').strip().lower()
        quality = quality_raw[:-1] if quality_raw.endswith('k') else quality_raw
        if not quality.isdigit():
            quality = '320'
        return quality

    def _base_ydl_opts(self, output_template: str, codec: str, quality: str) -> Dict:
        """Core yt-dlp options: format, template, FFmpeg audio post-processing."""
        return {
            'format': 'bestaudio/best',
            'outtmpl': output_template,
            'quiet': False,
            'no_warnings': False,
            'extract_flat': False,
            'writethumbnail': True,
            'postprocessors': [{
                'key': 'FFmpegExtractAudio',
                'preferredcodec': codec,
                'preferredquality': quality,
            }],
            'prefer_ffmpeg': True,
            'keepvideo': False,
            'noplaylist': True,
            # max_downloads is intentionally omitted: yt-dlp counts search +
            # download as two downloads and raises MaxDownloadsReached.
        }

    def _build_extractor_args(self) -> Dict:
        """Merge PO-token provider args with configured extractor args."""
        enable_pot = self._as_bool(self._cfg('enable_pot_provider', True), True)
        env_pot = os.environ.get('ENABLE_POT_PROVIDER')
        if env_pot is not None:
            enable_pot = self._as_bool(env_pot, True)
        pot_url = self._setting(
            'pot_provider_url', ('POT_PROVIDER_URL',), _DEFAULT_POT_URL)

        extractor_args: Dict[str, Dict] = {}
        if enable_pot:
            extractor_args['youtubepot-bgutilhttp'] = {'base_url': [pot_url]}

        extra_args: Dict[str, Dict] = {}
        cfg_args = self._cfg('ytdlp_extractor_args', None)
        if isinstance(cfg_args, dict):
            extra_args.update(cfg_args)
        env_args_raw = os.environ.get('YT_DLP_EXTRACTOR_ARGS')
        if env_args_raw and str(env_args_raw).strip():
            try:
                parsed = json.loads(env_args_raw)
                if isinstance(parsed, dict):
                    extra_args.update(parsed)
                else:
                    logger.warning('YT_DLP_EXTRACTOR_ARGS is not a JSON object; ignoring')
            except (ValueError, TypeError):
                logger.warning('YT_DLP_EXTRACTOR_ARGS is not valid JSON; ignoring')

        for key, value in extra_args.items():
            if not key or not isinstance(value, dict):
                continue
            if key == 'youtubepot-bgutilhttp':
                # Never let extra args clobber the configured POT endpoint.
                if enable_pot:
                    merged = dict(value)
                    merged['base_url'] = [pot_url]
                    extractor_args[key] = merged
            elif key in extractor_args and isinstance(extractor_args[key], dict):
                nested = dict(extractor_args[key])
                nested.update(value)
                extractor_args[key] = nested
            else:
                extractor_args[key] = dict(value)

        return extractor_args

    def _build_js_runtimes(self) -> Optional[Dict]:
        """Resolve JS runtimes for yt-dlp challenge solvers (deno first)."""
        js_runtimes = self._parse_js_runtimes(os.environ.get('YT_DLP_JS_RUNTIMES'))
        if js_runtimes is None:
            deno_path = os.path.expanduser(
                self._setting('deno_path', ('DENO_PATH',), _DEFAULT_DENO_PATH))
            if not os.path.isfile(deno_path):
                found = shutil.which('deno')
                if found:
                    deno_path = found
            if os.path.isfile(deno_path):
                js_runtimes = {'deno': {'path': deno_path}}
        return js_runtimes

    def _apply_config_file(self, ydl_opts: Dict) -> None:
        """Add an explicit yt-dlp config file path when configured."""
        config_file = os.environ.get('YT_DLP_CONFIG_FILE') or self._cfg('ytdlp_config_file', None)
        if config_file:
            ydl_opts['config_paths'] = [os.path.expanduser(str(config_file))]

    def _apply_cookies(self, ydl_opts: Dict) -> None:
            """Prepare the YouTube cookie file for yt-dlp.

            Cookies are encrypted at rest (Fernet via CookieBox) in
            download_dir/youtube_cookies.txt.enc. yt-dlp needs a Netscape-format
            cookiefile, so the plaintext is written to a temp file that is removed
            after the download completes (see _download_from_source cleanup).
            """
            cookies = self._cfg('youtube_cookies', None)
            enc_path = self.download_dir / 'youtube_cookies.txt.enc'
            if isinstance(cookies, str) and cookies.strip() and not cookies.startswith('***'):
                try:
                    box = CookieBox.load(
                        self.download_dir, has_value=True, allow_generate=True
                    )
                    if box is None:
                        raise RuntimeError('no cookie key available')
                    # Persist encrypted at rest; only rewrite when cookies change.
                    if getattr(self, '_youtube_cookies_written', None) != cookies:
                        enc_path.write_text(
                            box.encrypt(cookies), encoding='utf-8'
                        )
                        os.chmod(enc_path, 0o600)
                        self._youtube_cookies_written = cookies
                    # Decrypt to a temp plaintext file for yt-dlp; removed after use.
                    plaintext = box.decrypt(enc_path.read_text(encoding='utf-8'))
                    fd, cookie_path = tempfile.mkstemp(
                        prefix='youtube_cookies_', suffix='.txt',
                        dir=str(self.temp_dir),
                    )
                    try:
                        os.chmod(cookie_path, 0o600)
                        with os.fdopen(fd, 'w', encoding='utf-8') as f:
                            f.write(plaintext)
                    except Exception:
                        os.unlink(cookie_path)
                        raise
                    self._plaintext_cookie_path = cookie_path
                    ydl_opts['cookiefile'] = cookie_path
                except Exception:
                    logger.debug('Could not prepare YouTube cookies file')
            else:
                try:
                    enc_path.unlink(missing_ok=True)
                except OSError:
                    pass
                self._youtube_cookies_written = None

    def _build_ydl_opts(self, output_template: str) -> Dict:
        """
        Build the shared yt-dlp option dictionary.

        Mirrors the verified live setup: PO-token provider via
        youtubepot-bgutilhttp and a deno JS runtime, both configurable.
        """
        codec = self._resolve_codec()
        quality = self._resolve_quality()

        ydl_opts = self._base_ydl_opts(output_template, codec, quality)

        extractor_args = self._build_extractor_args()
        if extractor_args:
            ydl_opts['extractor_args'] = extractor_args

        js_runtimes = self._build_js_runtimes()
        if js_runtimes:
            ydl_opts['js_runtimes'] = js_runtimes

        self._apply_config_file(ydl_opts)
        self._apply_cookies(ydl_opts)

        # yt-dlp walks search-result pages one candidate at a time; expose
        # that position so a long search shows movement instead of looking
        # frozen between source attempts.
        ydl_opts['logger'] = _ProgressLogger(self._set_download_progress)

        return ydl_opts

    # ----------------------------------------------------------- progress
    @staticmethod
    def _progress_key(key=None):
        return key or getattr(PROGRESS_CONTEXT, 'key', None) or 'default'

    def set_progress_context(self, key):
        PROGRESS_CONTEXT.key = str(key) if key else 'default'

    def clear_progress_context(self):
        PROGRESS_CONTEXT.key = 'default'

    def get_download_progress(self, key=None):
        """Snapshot of one job's download attempt (safe cross-thread read)."""
        with _DOWNLOAD_PROGRESS_LOCK:
            _evict_stale_progress()
            return dict(DOWNLOAD_PROGRESS.get(self._progress_key(key), {}))

    def get_latest_download_progress(self):
        """Most recently updated snapshot, for the live status endpoint."""
        with _DOWNLOAD_PROGRESS_LOCK:
            _evict_stale_progress()
            latest = None
            for snapshot in DOWNLOAD_PROGRESS.values():
                if snapshot and (latest is None or
                                 snapshot.get('updated_at', 0) >= latest.get('updated_at', 0)):
                    latest = snapshot
            return dict(latest or {})

    def _set_download_progress(self, **updates):
        key = self._progress_key()
        with _DOWNLOAD_PROGRESS_LOCK:
            snapshot = DOWNLOAD_PROGRESS.setdefault(key, {})
            snapshot.update(updates)
            snapshot['updated_at'] = time.time()
            _evict_stale_progress()
            return dict(snapshot)

    def _add_source_attempt(self, source, status, reason=''):
        key = self._progress_key()
        with _DOWNLOAD_PROGRESS_LOCK:
            snapshot = DOWNLOAD_PROGRESS.setdefault(key, {})
            attempts = list(snapshot.get('attempts') or [])
            attempts.append({'source': str(source), 'status': status,
                             'reason': str(reason or '')})
            snapshot['attempts'] = attempts[-30:]
            snapshot['updated_at'] = time.time()
            _evict_stale_progress()
            return dict(snapshot)

    def reset_download_progress(self, key=None):
        with _DOWNLOAD_PROGRESS_LOCK:
            DOWNLOAD_PROGRESS.pop(self._progress_key(key), None)
            _evict_stale_progress()

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------
    def check_ytdlp(self) -> bool:
        """Check if yt-dlp is available"""
        try:
            import yt_dlp  # noqa: F401
            return True
        except ImportError:
            return False

    @staticmethod
    def is_duration_acceptable(actual, expected, tolerance: float = 0.10) -> bool:
        """
        Return True when ``actual`` is within ``tolerance`` (fraction) of
        ``expected``. An unknown duration cannot prove a mismatch, so it is
        accepted; no expectation at all always accepts.
        """
        if expected is None or actual is None:
            return True
        try:
            actual_value = float(actual)
            expected_value = float(expected)
            tolerance_value = float(tolerance)
        except (TypeError, ValueError):
            return True
        if expected_value <= 0:
            return True
        return abs(actual_value - expected_value) <= tolerance_value * expected_value

    def download_track(
        self,
        artist: str,
        title: str,
        album: str = '',
        output_format: str = 'mp3',
        source_priorities: list = None,
        expected_duration=None,
    ) -> Dict:
        """
        Download a track based on metadata.

        Args:
            artist: Artist name
            title: Track title
            album: Album name (optional)
            output_format: Desired output format
            source_priorities: Optional list of source priorities
            expected_duration: Expected track length in seconds (optional)

        Returns:
            Dict with success status, file path, duration, thumbnail path or error
        """
        try:
            # Metadata providers no longer rewrite the pre-download query:
            # on the live feeds that made searches return zero candidates.
            search_query = f"{artist} - {album} - {title}" if album else f"{artist} - {title}"
            logger.info(f"Searching for: {search_query}")

            if source_priorities:
                sources = self._build_source_list(search_query, source_priorities)
            else:
                sources = [
                    f"{self._search_prefix('ytsearch')}{search_query} site:music.youtube.com",  # YouTube Music search
                    f"{self._search_prefix('ytsearch')}{search_query}",  # YouTube search
                    f"{self._search_prefix('scsearch')}{search_query}",  # SoundCloud search
                ]

            self._set_download_progress(
                artist=artist, album=album or '', title=title,
                source=None, status='searching', attempts=[], pending=len(sources),
                candidate_index=0, candidate_total=0)

            tolerance = self._duration_tolerance()
            duration_rejects = []
            downloaded_file = None
            final_duration = None
            final_thumbnail = None
            final_acoustid = None
            acoustid_info = None
            last_error = None

            for index, source in enumerate(sources, 1):
                try:
                    self._set_download_progress(
                        source=source, status='trying',
                        pending=max(0, len(sources) - index))
                    logger.info(f"Trying source: {source}")
                    result = self._download_from_source(
                        source, artist, title, expected_duration=expected_duration)

                    if not result or not result.get('success'):
                        last_error = (result or {}).get('error')
                        self._add_source_attempt(source, 'failed', last_error)
                        continue

                    duration = result.get('duration')
                    if expected_duration is not None and not self.is_duration_acceptable(
                            duration, expected_duration, tolerance):
                        deviation = None
                        try:
                            deviation = abs(float(duration) - float(expected_duration)) / float(expected_duration)
                        except (TypeError, ValueError, ZeroDivisionError):
                            deviation = None
                        rejected = result.get('file_path')
                        if deviation is None or rejected is None:
                            if rejected:
                                self._delete_file(rejected)
                        else:
                            duration_rejects.append({
                                'source': source,
                                'file_path': rejected,
                                'duration': duration,
                                'deviation': deviation,
                                'thumbnail_path': result.get('thumbnail_path')})
                        logger.warning(
                            'Rejected candidate from %s: duration %s outside tolerance of %ss',
                            source, duration, expected_duration)
                        last_error = 'Duration mismatch'
                        self._add_source_attempt(source, 'rejected', last_error)
                        continue

                    acoustid_info = None
                    if self._as_bool(self._cfg('acoustid_verify_enabled', False), False) \
                            and self.acoustid_client is not None:
                        candidate = result.get('file_path')
                        if candidate:
                            try:
                                acoustid_info = self.acoustid_client.verify_file(
                                    candidate, artist=artist, title=title)
                            except Exception:
                                logger.debug('AcoustID verification unavailable')
                            if acoustid_info and not acoustid_info.get('verified'):
                                logger.warning(
                                    'Rejected candidate from %s: AcoustID score %s for %s',
                                    source, acoustid_info.get('score'),
                                    acoustid_info.get('name'))
                                self._delete_file(candidate)
                                last_error = 'AcoustID verification failed'
                                self._add_source_attempt(source, 'rejected', last_error)
                                continue
                            if acoustid_info:
                                self._add_source_attempt(
                                    source, 'verified',
                                    'AcoustID score %s' % acoustid_info.get('score'))

                    downloaded_file = result.get('file_path')
                    final_duration = duration
                    final_thumbnail = result.get('thumbnail_path')
                    final_acoustid = acoustid_info
                    if not acoustid_info:
                        self._add_source_attempt(source, 'success')
                    self._set_download_progress(status='downloaded', source=source,
                                                pending=max(0, len(sources) - index))
                    break

                except Exception as e:
                    logger.warning(f"Failed to download from source {source}: {e}")
                    last_error = str(e)
                    self._add_source_attempt(source, 'failed', last_error)
                    continue

            # Two-pass duration fallback
            if not downloaded_file and expected_duration is not None and duration_rejects:
                fallback_tol = self._duration_fallback_tolerance(tolerance)
                best = min(duration_rejects, key=lambda d: d['deviation'])
                if best and best['deviation'] <= fallback_tol:
                    candidate = best['file_path']
                    if candidate and os.path.isfile(candidate):
                        verify_ok = True
                        acoustid_info = None
                        info = None
                        if self._as_bool(self._cfg('acoustid_verify_enabled', False), False) \
                                and self.acoustid_client is not None:
                            try:
                                info = self.acoustid_client.verify_file(
                                    candidate, artist=artist, title=title)
                            except Exception:
                                logger.debug('AcoustID verification unavailable')
                            if info and not info.get('verified'):
                                verify_ok = False
                                logger.warning('Fallback candidate from %s failed AcoustID verification', best['source'])
                                self._delete_file(candidate)
                            elif info:
                                acoustid_info = info
                        if verify_ok:
                            downloaded_file = candidate
                            final_duration = best['duration']
                            final_thumbnail = best['thumbnail_path']
                            final_acoustid = acoustid_info
                            self._add_source_attempt(best['source'], 'accepted-fallback',
                                                        f'duration deviation {best["deviation"]*100:.1f}%')
                            self._set_download_progress(status='downloaded', source=best['source'], pending=0)
                    else:
                        logger.warning('No candidate within fallback duration tolerance (best deviation %.1f%% vs limit %.1f%%)', best['deviation']*100, fallback_tol*100)
                else:
                    logger.warning('Best fallback candidate exceeds two-pass fallback tolerance (%.1f%% > %.1f%%)', best['deviation']*100, fallback_tol*100)

                # delete remaining rejected files
                for r in duration_rejects:
                    if r['file_path'] != downloaded_file:
                        self._delete_file(r['file_path'])

            if downloaded_file:
                return {
                    'success': True,
                    'file_path': downloaded_file,
                    'artist': artist,
                    'title': title,
                    'duration': final_duration,
                    'thumbnail_path': final_thumbnail,
                    'acoustid': final_acoustid,
                }

            attempts = []
            try:
                attempts = self.get_download_progress().get('attempts') or []
            except Exception:
                pass
            _bot = 'Sign in to confirm' in str(last_error or '') or (
                'bot' in str(last_error or '').lower())
            if _bot and youtube_login:
                youtube_login.mark_relogin_required()
            return {
                'success': False,
                'error': last_error or 'Could not find track from any source',
                'duration': None,
                'thumbnail_path': None,
                'attempts': attempts[-8:],
            }

        except Exception as e:
            logger.error(f"Error downloading track: {e}", exc_info=True)
            return {
                'success': False,
                'error': str(e),
                'duration': None,
                'thumbnail_path': None,
            }

    def _metadata_order(self):
        """Configured provider order, sanitized and always complete."""
        known = ['spotify', 'discogs', 'musicbrainz', 'acoustid']
        raw = self._cfg('metadata_provider_order', None)
        order = []
        if isinstance(raw, (list, tuple)):
            for item in raw:
                name = str(item).strip().lower()
                if name in known and name not in order:
                    order.append(name)
        for name in known:
            if name not in order:
                order.append(name)
        return order

    def _refine_search_query(self, artist, title, album, expected_duration=None):
        """Build the query from the first enabled provider that resolves."""
        query = f"{artist} - {album} - {title}" if album else f"{artist} - {title}"
        source = 'plain'

        def spotify():
            nonlocal query, source
            if not self._as_bool(self._cfg('spotify_metadata_enabled', False), False) \
                    or self.spotify_client is None:
                return False
            duration_ms = None
            if expected_duration is not None:
                try:
                    duration_ms = int(float(expected_duration) * 1000)
                except (TypeError, ValueError):
                    pass
            try:
                metadata = self.spotify_client.resolve_track(
                    artist, title, album=album or None, duration_ms=duration_ms)
            except Exception:
                logger.debug('Spotify lookup unavailable; using plain query')
                return False
            try:
                refined = self.spotify_client.build_search_query(metadata) if metadata else None
            except Exception:
                refined = None
            if refined:
                query, source = refined, 'spotify'
                return True
            return False

        def discogs():
            nonlocal query, source
            if not self._as_bool(self._cfg('discogs_metadata_enabled', False), False) \
                    or self.discogs_client is None:
                return False
            try:
                release = self.discogs_client.resolve_track(
                    artist, title, album=album or None)
            except Exception:
                logger.debug('Discogs lookup unavailable; using current query')
                return False
            try:
                refined = self.discogs_client.build_search_query(release) if release else None
            except Exception:
                refined = None
            if refined:
                query, source = refined, 'discogs'
                return True
            return False

        def musicbrainz():
            nonlocal query, source
            if not self._as_bool(self._cfg('musicbrainz_metadata_enabled', False), False):
                return False
            if self.musicbrainz_client is None:
                return False
            try:
                recording = self.musicbrainz_client.resolve_track(
                    artist, title, album=album or None)
            except Exception:
                logger.debug('MusicBrainz lookup unavailable; using current query')
                return False
            try:
                refined = self.musicbrainz_client.build_search_query(recording) if recording else None
            except Exception:
                refined = None
            if refined:
                query, source = refined, 'musicbrainz'
                return True
            return False

        handlers = {'spotify': spotify, 'discogs': discogs,
                    'musicbrainz': musicbrainz}
        for name in self._metadata_order():
            handler = handlers.get(name)
            if handler and handler():
                break
        return query, source

    def _search_prefix(self, name: str) -> str:
        """yt-dlp search prefix with the configured candidate count."""
        try:
            count = int(float(self._cfg('search_results_per_source', 3)))
        except (TypeError, ValueError):
            count = 3
        return f"{name}{min(10, max(1, count))}:"

    def _duration_tolerance(self) -> float:
        raw = self._cfg('max_duration_deviation', 0.10)
        try:
            tolerance = float(raw)
        except (TypeError, ValueError):
            tolerance = 0.10
        if tolerance < 0:
            tolerance = 0.10
        if tolerance > 1:
            tolerance = tolerance / 100.0
        return tolerance

    def _duration_fallback_tolerance(self, primary: float) -> float:
        raw = self._cfg('max_duration_fallback_deviation', 0.25)
        try:
            tolerance = float(raw)
        except (TypeError, ValueError):
            tolerance = 0.25
        if tolerance < 0:
            tolerance = 0.25
        if tolerance > 1:
            tolerance = tolerance / 100.0
        return max(primary, tolerance)

    @staticmethod
    def _delete_file(path):
        try:
            if path and os.path.isfile(path):
                os.remove(path)
        except OSError:
            logger.debug('Could not remove rejected file: %s', path)

    # ------------------------------------------------------------------
    # Source construction
    # ------------------------------------------------------------------
    def _build_source_list(self, search_query: str, priorities: list) -> list:
        """Build ordered source list based on priorities.

        Spotify is a metadata provider only - it is never a download source
        and never falls back to a YouTube search here.
        """
        sources = []

        for priority in priorities:
            if not priority.get('enabled', True):
                continue

            name = priority.get('name', '').lower()
            search = priority.get('search', '').lower()
            prefix = priority.get('prefix')
            template = priority.get('template')
            disabled = priority.get('disabled', False)

            # If disabled, skip this entry
            if disabled:
                continue

            # Allow config-driven source prefixes/templates.
            # If a priority entry specifies a prefix/template, use it directly
            # instead of matching against the hard-coded if/elif chain below.
            if prefix is not None and template is not None:
                # custom_url prefix: substitute {query} into the template
                q = search_query.replace('"', '').replace("'", '').strip()
                sources.append(template.replace('{query}', q))
                continue

            if prefix is not None:
                # Standard yt-dlp search prefix (ytsearch, scsearch, dzsearch, etc.)
                q = search_query.replace('"', '').replace("'", '').strip()
                count = int(float(self._cfg('search_results_per_source', 3)))
                sources.append(f"{prefix}{min(10, max(1, count))}:{q}")
                continue

        # --- SOURCE REGISTRY SEARCH ---
        # First, match enabled priorities against registry by name/search terms
        priority_names = set()
        priority_searches = set()
        for priority in priorities:
            if not priority.get('enabled', True):
                continue
            priority_names.add(priority.get('name', '').lower())
            priority_searches.add(priority.get('search', '').lower())

        query_lower = search_query.lower()
        for entry in SOURCE_REGISTRY:
            matched = any(term in query_lower for term in entry["search_terms"])
            # Also match if priority name or search matches this registry entry
            if not matched:
                entry_name = entry["name"].lower()
                matched = (entry_name in priority_names or
                           any(entry_name in s for s in priority_searches) or
                           any(term in ' '.join(priority_names | priority_searches) for term in entry["search_terms"]))
            if not matched:
                continue

            # Skip metadata-only sources (they don't provide downloadable audio)
            if not entry.get("download_capable", True):
                continue

            # Rate limiting: medium-risk sources get fewer results per source
            risk = entry.get("anti_scraping_risk", "low")
            if risk in ("medium", "high", "very_high"):
                count = int(float(self._cfg('search_results_per_source', 3)))
                count = max(1, count // 2)  # halve results for medium-risk sources
            else:
                count = int(float(self._cfg('search_results_per_source', 3)))

            if entry["prefix"] is not None and entry["template"] is not None:
                q = search_query.replace('"', '').replace("'", '').strip()
                sources.append(entry["template"].replace('{query}', q))
            elif entry["prefix"] is not None:
                q = search_query.replace('"', '').replace("'", '').strip()
                sources.append(f"{entry['prefix']}{min(10, max(1, count))}:{q}")
                # Add fallback if specified
                fallback = entry.get("fallback")
                if fallback:
                    fb_prefix = fallback.get("prefix")
                    fb_template = fallback.get("template")
                    fb_query = fallback.get("query", "{query}")
                    if fb_prefix is not None:
                        fb_q = fb_query.replace("{query}", q)
                        sources.append(f"{fb_prefix}{min(10, max(1, count))}:{fb_q}")
                    elif fb_template is not None:
                        fb_q = fb_query.replace("{query}", q)
                        sources.append(fb_template.replace("{query}", fb_q))
            elif entry["template"] is not None:
                q = search_query.replace('"', '').replace("'", '').strip()
                sources.append(entry["template"].replace('{query}', q))
            else:
                name_lower = entry["name"]
                if 'youtube' in name_lower or 'music' in name_lower:
                    sources.append(f"{self._search_prefix('ytsearch')}{search_query}")
                elif 'soundcloud' in name_lower:
                    sources.append(f"{self._search_prefix('scsearch')}{search_query}")
                elif 'bandcamp' in name_lower:
                    sources.append(f"bandcamp:{search_query}")
                elif 'archive' in name_lower:
                    sources.append(f"https://archive.org/search.php?query={search_query.replace(' ', '+')}&and[]=mediatype:audio")
                elif 'audiomack' in name_lower:
                    sources.append(f"https://audiomack.com/search?q={search_query.replace(' ', '+')}")
                elif 'vimeo' in name_lower:
                    sources.append(f"https://vimeo.com/search?q={search_query.replace(' ', '+')}")
                elif 'dailymotion' in name_lower:
                    sources.append(f"https://www.dailymotion.com/search/{search_query.replace(' ', '+')}")
                elif 'tiktok' in name_lower:
                    sources.append(f"{self._search_prefix('ytsearch')}{search_query} tiktok")
                elif 'reverbnation' in name_lower:
                    sources.append(f"{self._search_prefix('ytsearch')}{search_query} reverbnation")
                elif 'mixcloud' in name_lower:
                    sources.append(f"https://www.mixcloud.com/search/?q={search_query.replace(' ', '+')}")
                elif 'apple-music' in name_lower:
                    sources.append(f"{self._search_prefix('ytsearch')}{search_query} apple music")
                elif 'deezer' in name_lower:
                    sources.append(f"{self._search_prefix('dzsearch')}{search_query}")
                    sources.append(f"{self._search_prefix('ytsearch')}{search_query} deezer")

        # If no sources were added, add default fallbacks
        if not sources:
            sources = [
                f"{self._search_prefix('ytsearch')}{search_query}",
                f"{self._search_prefix('scsearch')}{search_query}",
            ]

        return sources

    # ------------------------------------------------------------------
    # Download execution
    # ------------------------------------------------------------------
    def _download_from_source(
        self,
        source: str,
        artist: str,
        title: str,
        expected_duration=None,
    ) -> Dict:
        """Download from a specific source."""
        try:
            # Bandcamp queries are resolved to a concrete track/album URL.
            if source.startswith('bandcamp:'):
                query = source.split(':', 1)[1].strip()
                if BandcampResolver is None:
                    return {'success': False, 'error': 'Bandcamp resolver unavailable'}
                resolved = BandcampResolver().resolve(query)
                if not resolved:
                    return {'success': False, 'error': 'Bandcamp resolver found no track URL'}
                logger.info(f"Resolved Bandcamp source to: {resolved}")
                source = resolved

            # Sanitize filename
            safe_filename = self._sanitize_filename(f"{artist} - {title}")
            output_template = str(self.temp_dir / f"{safe_filename}.%(ext)s")
            ydl_opts = self._build_ydl_opts(output_template)

            try:
                with yt_dlp.YoutubeDL(ydl_opts) as ydl:
                    try:
                        # Extract info first to verify there is a result.
                        info = ydl.extract_info(source, download=False)
                        if not info or ('entries' in info and not info.get('entries')):
                            return {'success': False, 'error': 'No results found'}

                        # Re-running extract_info(source, download=True) on a search
                        # URL downloads every candidate in the result page (10
                        # full videos) before we pick the first one. Process the
                        # already-extracted result instead, so only the chosen
                        # candidate is fetched.
                        entries = info.get('entries') if isinstance(info, dict) else None
                        if entries is not None:
                            info = next((entry for entry in entries if entry), None)
                        if info is None:
                            return {'success': False, 'error': 'No results found'}
                        ydl.process_ie_result(info, download=True)
                    except Exception as e:
                        logger.warning(f"Extraction failed for {source}: {e}")
                        return {'success': False, 'error': str(e)}

                    duration, thumbnail_path = self._extract_info_fields(info, safe_filename)

                    # Resolve output extension from the configured codec so the
                    # expected file name matches what yt-dlp actually produces
                    # (FFmpegExtractAudio preferredcodec).
                    codec = self._resolve_codec()

                    expected_file = self.temp_dir / f"{safe_filename}.{codec}"
                    downloaded = expected_file if expected_file.exists() else None
                    if downloaded is None:
                        for candidate in sorted(self.temp_dir.glob(f"{safe_filename}.*")):
                            if candidate.suffix.lower() in _IMAGE_SUFFIXES:
                                continue
                            downloaded = candidate
                            break

                    if downloaded is None:
                        return {
                            'success': False,
                            'error': 'Downloaded file not found',
                            'duration': duration,
                            'thumbnail_path': thumbnail_path,
                        }

                    logger.info(f"Successfully downloaded: {downloaded}")
                    return {
                        'success': True,
                        'file_path': str(downloaded),
                        'duration': duration,
                        'thumbnail_path': thumbnail_path,
                    }
            finally:
                # Remove the transient plaintext cookie file after the download.
                cookie_path = getattr(self, '_plaintext_cookie_path', None)
                if cookie_path:
                    try:
                        os.unlink(cookie_path)
                    except OSError:
                        pass
                    self._plaintext_cookie_path = None

        except yt_dlp.utils.DownloadError as e:
            logger.warning(f"Download error: {e}")
            return {'success': False, 'error': str(e)}
        except Exception as e:
            logger.error(f"Unexpected error downloading: {e}", exc_info=True)
            return {'success': False, 'error': str(e)}

    def _extract_info_fields(self, info, safe_filename: str):
        """Pull duration and a local thumbnail path from extraction info."""
        duration = None
        thumbnail_path = None
        if not isinstance(info, dict):
            return duration, thumbnail_path

        raw_duration = info.get('duration')
        if raw_duration is not None:
            try:
                parsed = float(raw_duration)
                if parsed > 0:
                    duration = parsed
            except (TypeError, ValueError):
                duration = None

        thumbnails = info.get('thumbnails') or []
        if isinstance(thumbnails, list):
            for thumb in thumbnails:
                if not isinstance(thumb, dict):
                    continue
                local = thumb.get('filepath') or thumb.get('path')
                if local and os.path.isfile(str(local)):
                    thumbnail_path = str(local)
                    break

        if thumbnail_path is None:
            for suffix in _IMAGE_SUFFIXES:
                candidate = self.temp_dir / f"{safe_filename}{suffix}"
                if candidate.is_file():
                    thumbnail_path = str(candidate)
                    break

        if thumbnail_path is None:
            for candidate in sorted(self.temp_dir.glob(f"{safe_filename}.*")):
                if candidate.suffix.lower() in _IMAGE_SUFFIXES:
                    thumbnail_path = str(candidate)
                    break

        return duration, thumbnail_path

    def _sanitize_filename(self, filename: str) -> str:
        """Sanitize filename for safe file system storage"""
        invalid_chars = '<>:"/\\|?*'
        for char in invalid_chars:
            filename = filename.replace(char, '_')

        filename = filename.strip('. ')

        if len(filename) > 200:
            filename = filename[:200]

        return filename

    def resolve_target_path(
        self,
        target_path: str,
        path_mapping: Optional[Dict[str, str]] = None,
    ) -> str:
        """Resolve and validate a destination path before any filesystem change.

        Absolute paths only, and the resolved destination must stay below one
        of ``allowed_target_roots``. Mapping is applied first so a Lidarr path
        can still be translated to its container micro-path.
        """
        if not isinstance(target_path, str) or not target_path.strip():
            raise ValueError('Target path must be a non-empty string')
        target_path = target_path.replace('\\', '/')

        if path_mapping:
            for micro_path, lidarr_path in path_mapping.items():
                if not isinstance(micro_path, str) or not isinstance(lidarr_path, str):
                    continue
                micro_norm = micro_path.replace('\\', '/')
                lidarr_norm = lidarr_path.replace('\\', '/')
                if not micro_norm or not lidarr_norm:
                    continue
                if target_path.startswith(lidarr_norm):
                    target_path = target_path.replace(lidarr_norm, micro_norm, 1)
                    logger.info('Path mapping applied: %s -> %s',
                                lidarr_norm, micro_norm)
                    break

        target = Path(target_path)
        if not target.is_absolute():
            raise ValueError('Target path must be absolute')
        try:
            resolved = target.resolve(strict=False)
        except (OSError, RuntimeError) as exc:
            raise ValueError(f'Invalid target path: {exc}') from exc

        allowed = []
        for root in self.allowed_target_roots:
            try:
                allowed.append(Path(root).expanduser().resolve(strict=False))
            except (OSError, RuntimeError):
                continue
        for root in allowed:
            try:
                resolved.relative_to(root)
                return str(resolved)
            except ValueError:
                continue
        raise ValueError('Target path is outside the allowed download/library roots')

    def move_to_target(
        self,
        source_file: str,
        target_path: str,
        path_mapping: Optional[Dict[str, str]] = None,
    ) -> str:
        """Move file to target location with path mapping"""
        source = Path(source_file)
        target_path = self.resolve_target_path(target_path, path_mapping)
        target = Path(target_path)

        try:
            target.parent.mkdir(parents=True, exist_ok=True)

            logger.info(f"Moving file from {source} to {target}")
            shutil.move(str(source), str(target))

            logger.info(f"✅ Successfully moved file to: {target}")
            return str(target)

        except OSError as e:
            logger.error(f"❌ Error moving file to target: {e}", exc_info=True)
            return source_file

    def cleanup_temp(self):
        """Clean up temporary download directory"""
        try:
            for file in self.temp_dir.glob('*'):
                if file.is_file():
                    file.unlink()
            logger.info("Cleaned up temporary downloads")
        except Exception as e:
            logger.error(f"Error cleaning up temp directory: {e}")

    def get_supported_sources(self) -> list:
        """
        Get list of supported download sources.

        Spotify is listed as a metadata provider only, never as a download
        source.
        """
        return [
            'YouTube',
            'YouTube Music',
            'SoundCloud',
            'Bandcamp',
            'And many more supported by yt-dlp',
            'Spotify (metadata provider via SpotifyClient; not a download source)',
        ]


# SOURCE REGISTRY — data-driven source definitions.
# Each entry maps a source name to its search pattern and capabilities.
# Adding/removing sources is now a registry edit, not a code change.
SOURCE_REGISTRY = [
    # Download-capable sources
    # Low-risk sources
    {
        "name": "youtube-music",
        "search_terms": ["youtube", "music.youtube", "ytsearch"],
        "prefix": "ytsearch",
        "template": None,
        "download_capable": True,
        "anti_scraping_risk": "low",
    },
    {
        "name": "bandcamp",
        "search_terms": ["bandcamp", "bandcamp.com"],
        "prefix": None,
        "template": "bandcamp:{query}",
        "download_capable": True,
        "anti_scraping_risk": "low",
    },
    {
        "name": "archive-org",
        "search_terms": ["archive.org"],
        "prefix": "custom_url",
        "template": "https://archive.org/search.php?query={query}&and[]=mediatype:audio",
        "download_capable": True,
        "anti_scraping_risk": "low",
    },
    {
        "name": "mixcloud",
        "search_terms": ["mixcloud", "mixcloud.com"],
        "prefix": None,
        "template": "https://www.mixcloud.com/search/?q={query}",
        "download_capable": True,
        "anti_scraping_risk": "low",
    },
    # Medium-risk sources (rate limited via config)
    {
        "name": "soundcloud",
        "search_terms": ["soundcloud", "scsearch"],
        "prefix": "scsearch",
        "template": None,
        "download_capable": True,
        "anti_scraping_risk": "medium",
    },
    {
        "name": "audmack",
        "search_terms": ["audiomack", "audiomack.com"],
        "prefix": "custom_url",
        "template": "https://audiomack.com/search?q={query}",
        "download_capable": True,
        "anti_scraping_risk": "medium",
    },
    {
        "name": "dailymotion",
        "search_terms": ["dailymotion", "dailymotion.com"],
        "prefix": None,
        "template": "https://www.dailymotion.com/search/{query}",
        "download_capable": True,
        "anti_scraping_risk": "medium",
    },
    {
        "name": "vimeo",
        "search_terms": ["vimeo", "vimeo.com"],
        "prefix": None,
        "template": "https://vimeo.com/search?q={query}",
        "download_capable": True,
        "anti_scraping_risk": "medium",
    },
    {
        "name": "tiktok",
        "search_terms": ["tiktok"],
        "prefix": "ytsearch",
        "template": "{query} tiktok",
        "download_capable": True,
        "anti_scraping_risk": "medium",
    },
    {
        "name": "reverbnation",
        "search_terms": ["reverbnation"],
        "prefix": "ytsearch",
        "template": "{query} reverbnation",
        "download_capable": True,
        "anti_scraping_risk": "medium",
    },
    {
        "name": "apple-music",
        "search_terms": ["apple", "apple.com"],
        "prefix": "ytsearch",
        "template": "{query} apple music",
        "download_capable": True,
        "anti_scraping_risk": "medium",
    },
    {
        "name": "deezer",
        "search_terms": ["deezer", "deezer.com"],
        "prefix": "dzsearch",
        "template": None,
        "download_capable": True,
        "anti_scraping_risk": "medium",
        "fallback": {"prefix": "ytsearch", "query": "{query} deezer"},
    },
    # Metadata-only sources (never used for downloading)
    {
        "name": "spotify",
        "search_terms": ["spotify", "spotify.com"],
        "prefix": None,
        "template": None,
        "download_capable": False,
        "anti_scraping_risk": "low",
        "metadata_provider": True,
    },
    {
        "name": "discogs",
        "search_terms": ["discogs", "discogs.com"],
        "prefix": None,
        "template": None,
        "download_capable": False,
        "anti_scraping_risk": "low",
        "metadata_provider": True,
    },
    {
        "name": "musicbrainz",
        "search_terms": ["musicbrainz", "musicbrainz.org"],
        "prefix": None,
        "template": None,
        "download_capable": False,
        "anti_scraping_risk": "low",
        "metadata_provider": True,
    },
    {
        "name": "acoustid",
        "search_terms": ["acoustid", "acoustid.org"],
        "prefix": None,
        "template": None,
        "download_capable": False,
        "anti_scraping_risk": "low",
        "metadata_provider": True,
    },
]
