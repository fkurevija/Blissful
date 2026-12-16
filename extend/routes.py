"""
API Routes for Blissful
Defines all Flask routes and integrates with manager classes
"""

from flask import request, jsonify, render_template, Response, session
import logging
import os
from pathlib import Path

from .auth import (is_enabled, login_with_token, logout_session,
                   session_authenticated, token_is_valid, is_same_origin_request)
from .login_throttle import LoginThrottle, RedisLoginThrottle
from . import meta_tronome
from .youtube_login import YouTubeLoginService
from .trackseerr_client import (
    create_lidarr_client,
    create_request_client,
    create_trackseerr_client,
)

logger = logging.getLogger(__name__)


def _build_login_throttle(config_file):
    """Create the configured throttle store, failing closed on bad config."""
    backend = os.environ.get(
        "BLISSFUL_LOGIN_THROTTLE_BACKEND", "sqlite"
    ).strip().lower()
    throttle_db = os.environ.get("BLISSFUL_LOGIN_THROTTLE_DB") or str(
        Path(config_file).parent / "login_throttle.sqlite3")
    if backend == "sqlite":
        return LoginThrottle(throttle_db)
    if backend == "redis":
        redis_url = (os.environ.get("BLISSFUL_LOGIN_THROTTLE_REDIS_URL")
                     or os.environ.get("REDIS_URL"))
        if not redis_url:
            raise RuntimeError(
                "BLISSFUL_LOGIN_THROTTLE_BACKEND=redis requires "
                "BLISSFUL_LOGIN_THROTTLE_REDIS_URL (or REDIS_URL)"
            )
        # Construction pings Redis; an unavailable shared store fails
        # startup closed instead of leaving /api/login unthrottled.
        return RedisLoginThrottle(redis_url)
    raise RuntimeError(
        f"Unknown BLISSFUL_LOGIN_THROTTLE_BACKEND={backend!r}; "
        "use 'sqlite' or 'redis'"
    )


def _configure_meta_tronome(cfg):
    """Register the persisted meta-tronome URLs/extra allowlist."""
    urls = [cfg.get('meta_tronome_url') or '']
    raw = str(cfg.get('meta_tronome_urls') or '')
    urls.extend(u.strip().rstrip('/') for u in raw.split(',') if u.strip())
    meta_tronome.configure_allowed_hosts(
        cfg.get('meta_tronome_allowed_hosts'), urls)


def _normalize_root_folders(paths):
    """Normalize Lidarr/Trackseerr root-folder payloads to mapping rows."""
    if isinstance(paths, dict):
        paths = paths.get('root_folders') or paths.get('data') or []
    normalized = []
    for folder in paths or []:
        if isinstance(folder, str):
            source = folder
            suggested = folder
        elif isinstance(folder, dict):
            source = (folder.get('lidarr_path') or folder.get('path')
                      or folder.get('root_path') or folder.get('nativeFolderPath'))
            suggested = folder.get('suggested_local_path') or source
        else:
            continue
        if not source:
            continue
        normalized.append({
            'lidarr_path': str(source),
            'suggested_local_path': str(suggested or source),
        })
    return normalized


# Docs root resolved relative to this module (the app package), not CWD,
# so the endpoint works inside the container where CWD is /app/config
# rather than /app. Tests may monkeypatch extend.routes.DOCS_ROOT.
DOCS_ROOT = Path(__file__).resolve().parents[1] / 'docs'

def register_routes(app, config_manager, request_client=None, download_manager=None,
                    audio_converter=None, source_manager=None, auth_manager=None,
                    request_manager=None, album_manager=None, track_manager=None,
                    sources_api=None, system_utils=None, job_manager=None,
                    wanted_search=None, lidarr_client=None):
    """
    Register all API routes with the Flask app
    
    Args:
        app: Flask application instance
        config_manager: Configuration manager
        request_client: Request client (LidarrClient or TrackseerrClient)
        download_manager: Download manager
        audio_converter: Audio converter
        source_manager: Source manager
        auth_manager: Authentication manager
        request_manager: Request manager
        album_manager: Album download manager
        track_manager: Track download manager
        sources_api: Sources API manager
        system_utils: System utilities
    """
    if request_client is None:
        request_client = lidarr_client
    
    youtube_login = YouTubeLoginService()
    config_file = getattr(config_manager, "config_file", None)
    login_throttle = (_build_login_throttle(config_file)
                      if config_file is not None else None)

    def _json_object():
        data = request.get_json(silent=True)
        if not isinstance(data, dict):
            return None
        return data

    def _validate_target_path(value):
        """Reject client-supplied destinations outside the download roots."""
        if not value:
            return None
        resolver = getattr(download_manager, 'resolve_target_path', None)
        if not callable(resolver):
            return None
        mapping = config_manager.get_config().get('lidarr_path_mapping') or {}
        try:
            resolver(str(value), mapping)
        except ValueError as exc:
            return str(exc)
        return None


    def _remember_provider_user(result, provider):
        """Store the provider-verified user in this session.

        The request page must not be able to choose its username: the
        server authenticates the provider credentials and remembers the
        resulting identity. Only the display name/id is stored, never a
        provider password or access token.
        """
        if not isinstance(result, dict) or not result.get("success"):
            return False
        username = result.get("username")
        if not username:
            return False
        session["provider_user"] = str(username)
        user_id = result.get("user_id")
        if user_id is not None:
            session["provider_user_id"] = str(user_id)
        else:
            session.pop("provider_user_id", None)
        session["provider"] = provider
        return True

    # ==================== PAGE ROUTES ====================
    
    @app.route('/')
    def index():
        """Serve the configuration web interface"""
        return render_template('index.html')
    
    @app.route('/request')
    def request_page():
        """Serve the music request page"""
        return render_template('request.html')
    
    # ==================== HEALTH & CONFIG ====================
    
    @app.route('/api/health', methods=['GET'])
    def health_check():
        """Public health endpoint (never echoes credentials)."""
        health = {
            'status': 'healthy',
            'version': '1.0.0',
            'ffmpeg_available': audio_converter.check_ffmpeg(),
            'ytdlp_available': download_manager.check_ytdlp(),
        }
        try:
            health.update(system_utils.check_runtime_health())
        except Exception as exc:
            logger.warning("Runtime health check failed: %s", exc)
        health['trackseerr_reachable'] = False
        health['lidarr_reachable'] = False
        try:
            config = config_manager.get_config()
            # Check Trackseerr if configured. The primary auth path is
            # username/password (no feed token), so probe that path too by
            # logging in to establish the session the status endpoint needs.
            if config.get('trackseerr_url') and (
                    config.get('feed_token')
                    or (config.get('trackseerr_username') and config.get('trackseerr_password'))):
                probe = create_trackseerr_client(config_manager=config_manager)
                if probe.feed_token:
                    reachable = probe.test_connection().get('success')
                else:
                    reachable = probe.login().get('success')
                health['trackseerr_reachable'] = bool(reachable)
            # Also check Lidarr if configured (for backwards compatibility)
            if config.get('lidarr_url') and config.get('lidarr_api_key'):
                probe = create_lidarr_client(config_manager=config_manager)
                health['lidarr_reachable'] = bool(probe.test_connection().get('success'))
        except Exception as exc:
            logger.debug("Trackseerr/Lidarr health probe failed: %s", exc)
        return jsonify(health)

    @app.route('/api/auth/status', methods=['GET'])
    def auth_status():
        """Public status used by the UI to decide whether to show the gate."""
        required = is_enabled(config_manager)
        authenticated = bool(
            token_is_valid(config_manager)
            or (session_authenticated(config_manager) and is_same_origin_request())
        )
        return jsonify({'success': True, 'required': required,
                        'authenticated': authenticated})

    @app.route('/api/login', methods=['POST'])
    def login():
        """Exchange the API token for a signed session cookie."""
        data = request.get_json(silent=True)
        if not isinstance(data, dict):
            return jsonify({'success': False, 'error': 'JSON object required'}), 400
        if login_throttle is not None and is_enabled(config_manager):
            key = login_throttle.client_key()
            allowed, retry_after = login_throttle.check(key)
            if not allowed:
                response = jsonify({'success': False,
                                    'error': 'Too many login attempts. Try again later.'})
                response.status_code = 429
                response.headers['Retry-After'] = str(retry_after)
                return response
        if login_with_token(data.get('token'), config_manager):
            if login_throttle is not None and is_enabled(config_manager):
                login_throttle.reset(key)
            return jsonify({'success': True})
        if login_throttle is not None and is_enabled(config_manager):
            login_throttle.record_failure(key)
        # Deliberately identical for missing, malformed and wrong tokens.
        return jsonify({'success': False, 'error': 'Invalid or missing API token'}), 401

    @app.route('/api/logout', methods=['POST'])
    def logout():
        logout_session()
        return jsonify({'success': True})

    @app.route('/api/youtube/login/status', methods=['GET'])
    def youtube_login_status():
        """Report whether the optional browser login sidecar is usable."""
        status = youtube_login.status()
        config = config_manager.get_config()
        status['has_cookies'] = bool(config.get('youtube_cookies'))
        return jsonify(status)

    @app.route('/api/youtube/login/start', methods=['POST'])
    def youtube_login_start():
        result = youtube_login.start()
        if result.get('success'):
            result['novnc_url'] = youtube_login.novnc_url(request.host)
        return jsonify(result), 200 if result.get('success') else 503

    @app.route('/api/youtube/login/finish', methods=['POST'])
    def youtube_login_finish():
        result = youtube_login.finish(config_manager)
        return jsonify(result), 200 if result.get('success') else 400

    @app.route('/api/youtube/login/cancel', methods=['POST'])
    def youtube_login_cancel():
        return jsonify(youtube_login.cancel())

    @app.route('/api/config', methods=['GET'])
    def get_config():
        """Get current configuration"""
        config = config_manager.get_config()
        safe_config = config.copy()
        # Surface the resolved backend so the UI selector always matches a
        # known option, even when a legacy/invalid value is persisted.
        safe_config['library_manager'] = config_manager.resolve_library_manager()
        # Pattern-based secret masking: mask ANY key whose name looks
        # secret-like rather than a fixed allowlist. A legacy or misspelled
        # key (e.g. the old single-r trackseer_password) would otherwise
        # leak in plaintext because it was never enumerated. Masked values
        # round-trip safely: the UI maps ***MASKED*** to ***KEEP_EXISTING***
        # and the save path treats that as a keep-the-existing sentinel.
        _secret_hints = ('password', 'passwd', 'pwd', 'token', 'secret',
                         'cookie', 'credential', '_key', 'apikey')
        for _key in list(safe_config.keys()):
            if safe_config.get(_key) and any(
                    hint in _key.lower() for hint in _secret_hints):
                safe_config[_key] = '***MASKED***'
        return jsonify(safe_config)
    
    @app.route('/api/config', methods=['POST'])
    def save_config():
        """Merge the submitted fields over saved configuration and persist."""
        try:
            data = request.get_json(silent=True)
            if not isinstance(data, dict):
                return jsonify({'success': False, 'error': 'JSON object required'}), 400
            validator = getattr(config_manager, 'validate_submission', None)
            validation_error = validator(data) if callable(validator) else None
            if validation_error:
                return jsonify({'success': False, 'error': validation_error}), 400
            merged = config_manager.get_config()
            merged.update(data)
            _configure_meta_tronome(merged)
            valid, error = meta_tronome.validate(
                merged.get('meta_tronome_enabled'), merged.get('meta_tronome_url'))
            if not valid:
                return jsonify({'success': False, 'error': error}), 400
            if not config_manager.save_config(merged):
                return jsonify({'success': False, 'error': 'Could not write configuration'}), 500
            return jsonify({'success': True, 'message': 'Configuration saved successfully'})
        except Exception as e:
            logger.error(f"Error saving configuration: {e}")
            # Do not echo exception details; they can expose paths/config.
            return jsonify({'success': False, 'error': 'Could not save configuration'}), 500
    
    # ==================== AUTHENTICATION ROUTES ====================
    
    @app.route('/api/auth/jellyfin', methods=['POST'])
    def auth_jellyfin():
        """Authenticate with Jellyfin"""
        data = _json_object()
        if data is None:
            return jsonify({'success': False, 'error': 'JSON object required'}), 400
        username = data.get('username')
        password = data.get('password')
        
        result = auth_manager.authenticate_jellyfin(username, password)
        if isinstance(result, dict):
            _remember_provider_user(result, "jellyfin")
            result.pop('access_token', None)
        status_code = result.pop('status_code', 200) if isinstance(result, dict) else 200
        return jsonify(result), status_code
    
    @app.route('/api/auth/emby', methods=['POST'])
    def auth_emby():
        """Authenticate with Emby"""
        data = _json_object()
        if data is None:
            return jsonify({'success': False, 'error': 'JSON object required'}), 400
        username = data.get('username')
        password = data.get('password')
        
        result = auth_manager.authenticate_emby(username, password)
        if isinstance(result, dict):
            _remember_provider_user(result, "emby")
            result.pop('access_token', None)
        status_code = result.pop('status_code', 200) if isinstance(result, dict) else 200
        return jsonify(result), status_code
    
    @app.route('/api/auth/plex', methods=['POST'])
    def auth_plex():
        """Authenticate with Plex"""
        data = _json_object()
        if data is None:
            return jsonify({'success': False, 'error': 'JSON object required'}), 400
        username = data.get('username')
        password = data.get('password')
        
        result = auth_manager.authenticate_plex(username, password)
        if isinstance(result, dict):
            _remember_provider_user(result, "plex")
            result.pop('access_token', None)
        status_code = result.pop('status_code', 200) if isinstance(result, dict) else 200
        return jsonify(result), status_code
    
    # ==================== REQUEST SYSTEM ROUTES ====================
    
    @app.route('/api/request/config', methods=['GET'])
    def get_request_config():
        """Get request system configuration"""
        return jsonify(request_manager.get_request_config())
    
    @app.route('/api/request/search', methods=['POST'])
    def search_artists_for_request():
        """Search for artists via Lidarr API"""
        data = request.json
        term = data.get('term', '')
        result = request_manager.search_artists(term)
        return jsonify(result)
    
    @app.route('/api/request/logout', methods=['POST'])
    def logout_request():
        """Clear the provider identity bound to this session.

        Keeps the Blissful session/cookie intact so logging out of the request
        page does not log the user out of the rest of the UI. /api/request/add
        rejects requests once provider_user is gone.
        """
        session.pop("provider_user", None)
        session.pop("provider_user_id", None)
        session.pop("provider", None)
        return jsonify({'success': True})

    @app.route('/api/request/add', methods=['POST'])
    def add_artist_request():
        """Add an artist to Lidarr"""
        data = request.json
        artist_data = data.get('artist')
        monitored = data.get('monitored', False)
        # Never trust a client-supplied username. The provider login
        # above authenticated the user and stored their verified identity
        # in this server-side session.
        username = session.get('provider_user')
        if not username:
            return jsonify({'success': False,
                            'error': 'Provider login required'}), 403
        
        result = request_manager.add_artist_request(artist_data, username, monitored)
        return jsonify(result)
    
    # ==================== ALBUM ROUTES ====================
    
    @app.route('/api/album-info/<album_id>', methods=['GET'])
    def get_album_info(album_id):
        """Fetch album information from Lidarr API"""
        result = album_manager.get_album_info(album_id)
        if not result['success']:
            return jsonify(result), 404 if 'not found' in result.get('error', '') else 400
        return jsonify(result)
    
    @app.route('/api/album-tracks/<album_id>', methods=['GET'])
    def get_album_tracks(album_id):
        """Fetch album tracks with their file status"""
        result = album_manager.get_album_tracks(album_id)
        if not result['success']:
            return jsonify(result), 404 if 'not found' in result.get('error', '') else 400
        return jsonify(result)
    
    @app.route('/api/download-album', methods=['POST'])
    def download_album():
        """Queue only the tracks Lidarr still reports as missing."""
        data = _json_object()
        if data is None:
            return jsonify({'success': False, 'error': 'JSON object required'}), 400
        
        required_fields = ['artist', 'album', 'tracks']
        for field in required_fields:
            if not data.get(field):
                return jsonify({
                    'success': False,
                    'error': f'Missing required field: {field}'
                }), 400
        
        tracks = data.get('tracks', [])
        if not isinstance(tracks, list) or not all(isinstance(track, dict) for track in tracks):
            return jsonify({'success': False, 'error': 'tracks must be an array of objects'}), 400
        target_error = _validate_target_path(data.get('target_path'))
        if target_error:
            return jsonify({'success': False, 'error': target_error}), 400
        for track in tracks:
            if isinstance(track, dict):
                track_error = _validate_target_path(track.get('target_path'))
                if track_error:
                    return jsonify({'success': False, 'error': track_error}), 400
        album_id = data.get('album_id')
        skipped_existing = 0
        if album_id and tracks:
            # Lidarr is authoritative for which tracks are already imported:
            # a manual album download backfills gaps, it never re-downloads
            # the whole album. A failed lookup keeps the supplied track list
            # so a Lidarr outage cannot block a manual download.
            try:
                status = album_manager.get_album_tracks(album_id)
            except Exception as exc:
                logger.warning('Cannot check missing tracks for album %s: %s',
                               album_id, exc)
                status = None
            if status and status.get('success'):
                def norm(value):
                    return ' '.join(str(value or '').strip().lower().split())

                lidarr_tracks = [t for t in (status.get('tracks') or [])
                                 if isinstance(t, dict)]
                existing_ids = {str(t.get('id')) for t in lidarr_tracks
                                if t.get('hasFile') and t.get('id') is not None}
                existing_titles = {norm(t.get('title')) for t in lidarr_tracks
                                   if t.get('hasFile') and norm(t.get('title'))}
                existing_numbered = {
                    (norm(t.get('title')), str(t.get('trackNumber')))
                    for t in lidarr_tracks
                    if t.get('hasFile') and norm(t.get('title'))
                    and t.get('trackNumber') is not None
                }
                all_titles = [norm(t.get('title')) for t in lidarr_tracks
                              if norm(t.get('title'))]
                unique_titles = {title for title in all_titles
                                 if all_titles.count(title) == 1}

                def already_imported(track):
                    if not isinstance(track, dict):
                        return False
                    if track.get('hasFile') is False:
                        return False
                    if track.get('hasFile') is True:
                        return True
                    ids = [track.get('id'), track.get('trackId')]
                    if any(value is not None and str(value) in existing_ids
                           for value in ids):
                        return True
                    title = norm(track.get('title'))
                    if not title:
                        return False
                    if track.get('trackNumber') is not None:
                        return ((title, str(track.get('trackNumber')))
                                in existing_numbered)
                    return title in existing_titles and title in unique_titles

                before = len(tracks)
                tracks = [t for t in tracks if not already_imported(t)]
                skipped_existing = before - len(tracks)

        if not tracks:
            return jsonify({
                'success': True,
                'queued': False,
                'tracks_queued': 0,
                'skipped_existing': skipped_existing,
                'message': 'No missing tracks for this album',
            }), 200

        payload = {
            'artist': data.get('artist'),
            'album': data.get('album'),
            'album_id': album_id,
            'tracks': tracks,
            'target_path': data.get('target_path', ''),
            'source': data.get('source', 'manual'),
            'skipped_existing': skipped_existing,
        }
        if job_manager and config_manager.get_setting('enable_jobs', True):
            job, duplicate = job_manager.enqueue('album', payload)
            return jsonify({
                'success': True,
                'queued': True,
                'duplicate': duplicate,
                'job': job,
                'tracks_queued': len(tracks),
                'skipped_existing': skipped_existing,
            }), 202
        result = album_manager.download_album(**{k: payload[k] for k in
                                                 ('artist', 'album', 'tracks', 'target_path', 'album_id')})
        result['skipped_existing'] = skipped_existing
        return jsonify(result)

    # ==================== JOB ROUTES ====================

    @app.route('/api/jobs', methods=['GET'])
    def list_jobs():
        """List recent download jobs."""
        if not job_manager:
            return jsonify({'success': False, 'error': 'Job queue unavailable'}), 404
        status = request.args.get('status')
        limit = request.args.get('limit', 100)
        try:
            limit = int(limit)
        except (ValueError, TypeError):
            limit = 100
        return jsonify({'success': True, 'jobs': job_manager.list_jobs(limit=limit, status=status)})

    @app.route('/api/jobs/<job_id>', methods=['GET'])
    def get_job(job_id):
        """Get a single job by ID."""
        if not job_manager:
            return jsonify({'success': False, 'error': 'Job queue unavailable'}), 404
        job = job_manager.get_job(job_id)
        if job is None:
            return jsonify({'success': False, 'error': 'Job not found'}), 404
        return jsonify({'success': True, 'job': job})

    @app.route('/api/jobs/<job_id>/retry', methods=['POST'])
    def retry_job(job_id):
        if not job_manager:
            return jsonify({'success': False, 'error': 'Job queue unavailable'}), 404
        job, changed = job_manager.retry(job_id)
        if job is None:
            return jsonify({'success': False, 'error': 'Job not found'}), 404
        if wanted_search and job and job.get('kind') in ('search', 'cleanup'):
            wanted_search.wake_retry_dispatcher()
        return jsonify({'success': True, 'job': job, 'restarted': changed})

    @app.route('/api/jobs/<job_id>/retry-track', methods=['POST'])
    def retry_failed_track(job_id):
        """Re-queue a single failed track from an existing job."""
        if not job_manager:
            return jsonify({'success': False, 'error': 'Job queue unavailable'}), 404
        job = job_manager.get_job(job_id)
        if job is None:
            return jsonify({'success': False, 'error': 'Job not found'}), 404
        data = request.json or {}
        title = str(data.get('title') or '').strip()
        if not title:
            return jsonify({'success': False, 'error': 'Missing track title'}), 400
        payload = job.get('payload') or {}
        tracks = payload.get('tracks') or payload.get('pending_tracks') or []
        wanted = title.lower()
        track = next((t for t in tracks
                      if isinstance(t, dict)
                      and str(t.get('title') or '').strip().lower() == wanted), None)
        if track is None:
            failures = (job.get('result') or {}).get('failures') or []
            track = next((f for f in failures
                          if isinstance(f, dict)
                          and str(f.get('title') or '').strip().lower() == wanted), None)
        if track is None:
            return jsonify({'success': False, 'error': 'Track not found in job'}), 404
        entry = {k: v for k, v in dict(track).items()
                 if k not in ('success', 'error', 'attempts')}
        entry.setdefault('title', title)
        new_payload = {
            'artist': payload.get('artist', ''),
            'album': payload.get('album', ''),
            'album_id': payload.get('album_id'),
            'tracks': [entry],
            'target_path': entry.get('target_path') or payload.get('target_path', ''),
            'source': 'track-retry',
        }
        new_job, duplicate = job_manager.enqueue(
            'album', new_payload,
            dedupe_key=f"track-retry:{job_id}:{wanted}")
        return jsonify({'success': True, 'queued': True,
                        'job': new_job, 'duplicate': duplicate}), 202

    @app.route('/api/jobs/<job_id>/cancel', methods=['POST'])
    def cancel_job(job_id):
        if not job_manager:
            return jsonify({'success': False, 'error': 'Job queue unavailable'}), 404
        ok = job_manager.cancel_job(job_id)
        if not ok:
            return jsonify({'success': False, 'error': 'Job not found or not cancellable'}), 404
        return jsonify({'success': True})

    @app.route('/api/jobs/<job_id>', methods=['DELETE'])
    def delete_job(job_id):
        if not job_manager:
            return jsonify({'success': False, 'error': 'Job queue unavailable'}), 404
        removed = job_manager.delete_job(job_id)
        return jsonify({'success': removed, 'removed': removed}), (200 if removed else 404)

    @app.route('/api/jobs/clear-finished', methods=['POST'])
    def clear_finished_jobs():
        if not job_manager:
            return jsonify({'success': False, 'error': 'Job queue unavailable'}), 404
        removed = job_manager.clear_finished()
        return jsonify({'success': True, 'removed': removed})

    # ==================== FAILED TRACK CACHE ROUTES ====================

    @app.route('/api/failed-tracks', methods=['GET'])
    def list_failed_tracks():
        """List all permanently-failed tracks excluded from future searches."""
        if not job_manager or not job_manager.failed_track_cache:
            return jsonify({'success': False, 'error': 'Failure cache unavailable'}), 404
        failures = job_manager.failed_track_cache.list_failures()
        return jsonify({'success': True, 'failures': failures,
                        'count': len(failures)})

    @app.route('/api/failed-tracks/retry', methods=['POST'])
    def retry_failed_track_from_cache():
        """Remove a track from the failure cache and re-queue it for download.

        Body: { "album_id": ..., "track_title": "..." }
        """
        if not job_manager or not job_manager.failed_track_cache:
            return jsonify({'success': False, 'error': 'Failure cache unavailable'}), 404
        data = _json_object()
        if data is None:
            return jsonify({'success': False, 'error': 'JSON object required'}), 400
        target_error = _validate_target_path(data.get('target_path'))
        if target_error:
            return jsonify({'success': False, 'error': target_error}), 400
        album_id = data.get('album_id')
        track_title = str(data.get('track_title') or '').strip()
        if not track_title:
            return jsonify({'success': False, 'error': 'Missing track_title'}), 400
        if not job_manager.failed_track_cache.clear_failure(album_id, track_title):
            return jsonify({'success': False, 'error': 'Track not in failure cache'}), 404

        # Re-queue the track as a new album job with a single track.
        # Find the album title from the failure entry.
        album_title = ''
        for f in job_manager.failed_track_cache.list_failures():
            if (str(f.get('album_id')) == str(album_id)
                    and str(f.get('track_title')) == track_title):
                album_title = f.get('album_title', '')
                break

        payload = {
            'artist': data.get('artist', ''),
            'album': album_title,
            'album_id': album_id,
            'tracks': [{'title': track_title}],
            'target_path': data.get('target_path', ''),
            'source': 'failed-track-retry',
        }
        new_job, duplicate = job_manager.enqueue(
            'album', payload,
            dedupe_key='failed-track-retry:' + str(album_id) + ':' + track_title)
        if wanted_search and new_job:
            wanted_search.wake_retry_dispatcher()
        return jsonify({'success': True, 'queued': True,
                        'job': new_job, 'duplicate': duplicate}), 202

    @app.route('/api/failed-tracks/clear-all', methods=['DELETE'])
    def clear_all_failed_tracks():
        """Remove every track from the permanent-failure cache."""
        if not job_manager or not job_manager.failed_track_cache:
            return jsonify({'success': False, 'error': 'Failure cache unavailable'}), 404
        count = job_manager.failed_track_cache.clear_all_failures()
        return jsonify({'success': True, 'cleared': count})

    @app.route('/api/lidarr/webhook', methods=['POST'])
    def lidarr_webhook():
        """Accept a Lidarr webhook and enqueue the album it refers to."""
        if not job_manager:
            return jsonify({'success': False, 'error': 'Job queue unavailable'}), 404
        data = _json_object()
        if data is None:
            return jsonify({'success': False, 'error': 'JSON object required'}), 400
        target_error = _validate_target_path(data.get('path'))
        if target_error:
            return jsonify({'success': False, 'error': target_error}), 400
        tracks = data.get('tracks') or []
        if not isinstance(tracks, list) or not all(isinstance(track, dict) for track in tracks):
            return jsonify({'success': False, 'error': 'tracks must be an array of objects'}), 400
        payload = {
            'artist': (data.get('artist') or {}).get('artistName') or data.get('artistName', ''),
            'album': data.get('album') or data.get('albumTitle', ''),
            'album_id': data.get('albumId'),
            'tracks': tracks,
            'target_path': data.get('path', ''),
            'source': 'lidarr-webhook',
        }
        if not payload['artist'] or not payload['album']:
            return jsonify({'success': False, 'error': 'Webhook missing artist/album'}), 400
        job, duplicate = job_manager.enqueue('album', payload)
        return jsonify({'success': True, 'queued': True, 'duplicate': duplicate, 'job': job}), 202
    
    # ==================== TRACK DOWNLOAD ROUTE ====================
    
    @app.route('/api/download-track', methods=['POST'])
    def download_track():
        """Download a track based on metadata — enqueues as a job so it appears
        in the job table like any other Blissful download."""
        data = _json_object()
        if data is None:
            return jsonify({'success': False, 'error': 'JSON object required'}), 400

        target_error = _validate_target_path(data.get('target_path'))
        if target_error:
            return jsonify({'success': False, 'error': target_error}), 400

        # Validate required fields
        required_fields = ['artist', 'title']
        for field in required_fields:
            if not data.get(field):
                return jsonify({
                    'success': False,
                    'error': f'Missing required field: {field}'
                }), 400

        if not job_manager:
            return jsonify({'success': False, 'error': 'Job queue unavailable'}), 404

        # Enqueue as a track job so a single-track download appears as a single
        # track in the job table rather than the whole album, and goes through
        # the worker (retry, progress tracking, etc.) like any other download.
        payload = {
            'artist': data.get('artist', ''),
            'album': data.get('album', ''),
            'album_id': data.get('album_id'),
            'tracks': [{
                'title': data.get('title'),
                'track_number': data.get('track_number', 1),
                'disc_number': data.get('disc_number'),
                'year': data.get('year'),
                'genre': data.get('genre'),
            }],
            'target_path': data.get('target_path', ''),
            'source': 'track-download',
            'expected_duration': data.get('duration'),
        }
        new_job, duplicate = job_manager.enqueue(
            'track', payload,
            dedupe_key='track-download:' + str(data.get('album_id') or '') + ':' + str(data.get('title'))
        )
        if wanted_search and new_job:
            wanted_search.wake_retry_dispatcher()
        return jsonify({'success': True, 'queued': True,
                        'message': 'Download queued',
                        'job': new_job, 'duplicate': duplicate}), 202
    
    # ==================== LIDARR ROUTES ====================
    
    def _lidarr_from_request(data):
        """Build a client from the request, falling back to saved settings."""
        saved = config_manager.get_config()
        url = data.get('lidarr_url') or saved.get('lidarr_url', '')
        api_key = data.get('lidarr_api_key') or saved.get('lidarr_api_key', '')
        if api_key in ('***KEEP_EXISTING***', '***MASKED***'):
            api_key = saved.get('lidarr_api_key', '')
        if not url or not api_key:
            return None, 'Lidarr URL and API key are required'
        return create_lidarr_client(url=url, api_key=api_key), None

    @app.route('/api/test-lidarr', methods=['POST'])
    def test_lidarr_connection():
        """Test Lidarr connection without ever returning the API key."""
        try:
            data = _json_object()
            if data is None:
                return jsonify({'success': False, 'error': 'JSON object required'}), 400
            client, error = _lidarr_from_request(data)
            if error:
                return jsonify({'success': False, 'error': error}), 400
            return jsonify(client.test_connection())
        except Exception:
            logger.exception("Error testing Lidarr connection")
            return jsonify({'success': False, 'error': 'Unable to test Lidarr connection'}), 500
    @app.route('/api/test-trackseerr', methods=['POST'])
    def test_trackseerr_connection():
        """Test Trackseerr by logging in and persist the returned user ID."""
        try:
            data = _json_object()
            if data is None:
                return jsonify({'success': False, 'error': 'JSON object required'}), 400
            saved = config_manager.get_config()
            url = data.get('trackseerr_url') or saved.get('trackseerr_url', '')
            username = data.get('trackseerr_username') or saved.get('trackseerr_username', '')
            raw_password = data.get('trackseerr_password')
            password_supplied = bool(raw_password) and raw_password not in (
                '***MASKED***', '***KEEP_EXISTING***', '***')
            if not url:
                return jsonify({'success': False, 'error': 'Trackseerr URL is required'}), 400
            if password_supplied:
                password = raw_password
            elif url.rstrip('/') == saved.get('trackseerr_url', '').rstrip('/'):
                # Same instance as the saved config: reuse the saved password.
                password = saved.get('trackseerr_password', '')
            else:
                # The request targets a different Trackseerr instance than the
                # saved config. Never send the saved password to an arbitrary
                # URL; the caller must supply a password for this instance.
                return jsonify({'success': False,
                                'error': ('Password is required when testing a Trackseerr '
                                          'URL different from the saved configuration.')}), 400
            if not username or not password:
                return jsonify({'success': False,
                                'error': 'Trackseerr username and password are required'}), 400

            client = create_trackseerr_client(
                url=url, feed_token='', username=username, password=password,
                config_manager=config_manager)
            login = client.login()
            if not login.get('success'):
                return jsonify(login), 400

            user = login.get('user') or {}
            user_id = user.get('id')
            save = {
                'trackseerr_url': url,
                'trackseerr_username': username,
            }
            if password_supplied:
                save['trackseerr_password'] = password
            if user_id not in (None, '', 0):
                save['trackseerr_user_id'] = user_id
            if not config_manager.save_config(save):
                return jsonify({'success': False,
                                'error': 'Logged in, but could not save the Trackseerr user ID'}), 500

            status = client.test_connection()
            if not status.get('success'):
                return jsonify(status), 400

            message = login.get('message') or 'Logged in'
            if user_id not in (None, '', 0):
                message = f"{message} (user ID {user_id})"
            return jsonify({'success': True, 'message': message,
                            'user': user, 'user_id': user_id})
        except Exception:
            logger.exception("Error testing Trackseerr connection")
            return jsonify({'success': False, 'error': 'Unable to test Trackseerr connection'}), 500

    @app.route('/api/test-meta-tronome', methods=['POST'])
    def test_meta_tronome():
        """Test a meta-tronome proxy URL without persisting it."""
        # Without auth, only an explicit allowlist may use this SSRF-facing
        # endpoint; otherwise any LAN client could probe internal services.
        _configure_meta_tronome(config_manager.get_config())
        if not is_enabled(config_manager) and not meta_tronome.allowed_hosts():
            return jsonify({
                'success': False,
                'error': ('Meta-tronome testing requires '
                          'META_TRONOME_ALLOWED_HOSTS when auth is disabled.'),
            }), 403
        try:
            data = _json_object()
            if data is None:
                return jsonify({'success': False, 'error': 'JSON object required'}), 400
            url = data.get('url', '')
            ok, message = meta_tronome.probe(url)
            if ok:
                return jsonify({'success': True, 'message': message})
            return jsonify({'success': False, 'error': message}), 400
        except Exception:
            logger.exception("Error testing meta-tronome")
            return jsonify({'success': False, 'error': 'Unable to test meta-tronome'}), 500

    @app.route('/api/lidarr-paths', methods=['POST'])
    def get_lidarr_paths():
        """Get root folders from Lidarr for path mapping"""
        try:
            data = _json_object()
            if data is None:
                return jsonify({'success': False, 'error': 'JSON object required'}), 400
            client, error = _lidarr_from_request(data)
            if error:
                return jsonify({'success': False, 'error': error}), 400
            lidarr = client

            status = lidarr.test_connection()
            if not status.get('success'):
                return jsonify(status), 400
            
            paths = lidarr.get_root_folders()
            
            if paths:
                return jsonify({
                    'success': True,
                    'paths': paths
                })
            else:
                return jsonify({
                    'success': False,
                    'error': 'No root folders found in Lidarr'
                })
                
        except Exception:
            logger.exception("Error getting Lidarr paths")
            return jsonify({'success': False, 'error': 'Unable to get Lidarr paths'}), 500

    @app.route('/api/library-paths', methods=['POST'])
    def get_library_paths():
        """Get root folders from the configured library manager for path mapping."""
        try:
            data = _json_object()
            if data is None:
                return jsonify({'success': False, 'error': 'JSON object required'}), 400
            saved = config_manager.get_config()
            manager = config_manager.resolve_library_manager()
            if manager == 'trackseerr':
                url = str(saved.get('trackseerr_url') or '').strip()
                username = str(saved.get('trackseerr_username') or '').strip()
                password = str(saved.get('trackseerr_password') or '')
                if not url:
                    return jsonify({'success': False, 'error': 'Trackseerr URL is required'}), 400
                if not username or not password:
                    return jsonify({'success': False,
                                    'error': 'Trackseerr username and password are required'}), 400
                client = create_trackseerr_client(
                    url=url, feed_token='', username=username, password=password,
                    config_manager=config_manager)
                login = client.login()
                if not login.get('success'):
                    return jsonify(login), 400
                user = login.get('user') or {}
                user_id = user.get('id')
                if user_id not in (None, '', 0):
                    config_manager.save_config({'trackseerr_user_id': user_id})
                label = 'Trackseerr'
            else:
                url = str(saved.get('lidarr_url') or '').strip()
                api_key = str(saved.get('lidarr_api_key') or '').strip()
                if not url or not api_key:
                    return jsonify({'success': False, 'error': 'Lidarr URL and API key are required'}), 400
                client = create_lidarr_client(url=url, api_key=api_key)
                label = 'Lidarr'
            status = client.test_connection()
            if not status.get('success'):
                return jsonify(status), 400
            try:
                paths = _normalize_root_folders(client.get_root_folders())
            except Exception:
                # Trackseerr may not expose a root-folder endpoint; fall back
                # to the paths of the albums in its library.
                logger.info("Library manager root-folder endpoint unavailable; using library items")
                paths = []
            if not paths and manager == 'trackseerr':
                try:
                    if hasattr(client, 'get_library_albums_paginated'):
                        albums = client.get_library_albums_paginated() or []
                    else:
                        albums = client.get_library_albums() or []
                    if isinstance(albums, dict):
                        albums = (albums.get('albums') or albums.get('data')
                                  or albums.get('items') or [])
                    rows = []
                    for album in albums or []:
                        if isinstance(album, str):
                            source = album
                        elif isinstance(album, dict):
                            source = (album.get('path') or album.get('album_path')
                                      or album.get('directory') or album.get('albumPath'))
                        else:
                            continue
                        if source:
                            rows.append({'lidarr_path': str(source),
                                         'suggested_local_path': str(source)})
                    paths = rows
                except Exception:
                    logger.info("Could not read library albums for path mapping")
                    paths = []
            if paths:
                return jsonify({'success': True, 'paths': paths, 'library_manager': manager})
            return jsonify({'success': False, 'error': f'No root folders/paths found in {label}'})
        except Exception:
            logger.exception("Error getting library paths")
            return jsonify({'success': False, 'error': 'Unable to get library paths'}), 500

    # ==================== WANTED SEARCH / STALE CLEANUP ====================

    def _get_trackseerr_wanted_items(config_manager):
        """Return Trackseerr library albums that still have missing tracks.

        Trackseerr has no Lidarr-style Wanted/Missing list, so we scan its
        library albums and report any album whose tracks are not all present
        on disk.  Mirrors the shape of Lidarr wanted items so the UI tab works
        for either backend.
        """
        saved = config_manager.get_config()
        url = str(saved.get('trackseerr_url') or '').strip()
        username = str(saved.get('trackseerr_username') or '').strip()
        password = str(saved.get('trackseerr_password') or '')
        if not url:
            return {'success': False, 'error': 'Trackseerr URL is required'}
        if not username or not password:
            return {'success': False,
                    'error': 'Trackseerr username and password are required'}
        client = create_trackseerr_client(
            url=url, feed_token='', username=username, password=password,
            config_manager=config_manager)
        login = client.login()
        if not login.get('success'):
            return login
        try:
            albums = client.get_library_albums_paginated(limit=100, max_pages=10) or []
        except Exception as exc:
            logger.exception("Failed to load Trackseerr library albums for wanted scan")
            return {'success': False, 'error': 'Could not load Trackseerr library albums'}
        wanted = []
        for album in albums or []:
            if not isinstance(album, dict):
                continue
            album_id = album.get('id')
            if album_id is None:
                continue
            try:
                tracks = client.get_album_tracks(album_id) or []
            except Exception:
                logger.warning("Failed to load tracks for Trackseerr album %s, skipping", album_id)
                continue
            missing = sum(
                1 for t in tracks or []
                if isinstance(t, dict) and t.get('hasFile') is False)
            if missing == 0:
                continue
            title = str(album.get('title') or album.get('albumTitle') or '')
            artist = str(album.get('artist') or album.get('artistName') or '')
            wanted.append({
                'id': album_id,
                'albumId': album_id,
                'artistId': album.get('artistId'),
                'artist': artist,
                'title': title,
                'albumType': str(album.get('albumType') or ''),
                'secondaryTypes': [],
                'releaseDate': str(album.get('releaseDate') or ''),
                'missing': missing,
                'monitored': True,
                'label': '%s - %s' % (artist, title) if artist and title else
                       (artist or title or 'Wanted album %s' % album_id),
            })
        return {'success': True, 'items': wanted}

    @app.route('/api/wanted', methods=['GET'])
    def get_wanted_items():
        # Follow the configured library manager: Trackseerr has its own
        # library (no Lidarr-style Wanted/Missing list), Lidarr keeps the
        # existing wanted_search behaviour.
        if config_manager.resolve_library_manager() == 'trackseerr':
            result = _get_trackseerr_wanted_items(config_manager)
            if not result.get('success'):
                return jsonify(result), 400
            return jsonify(result)
        if not wanted_search:
            return jsonify({'success': False, 'error': 'Wanted search unavailable'}), 404
        return jsonify({'success': True, 'items': wanted_search.get_wanted()})

    @app.route('/api/stale-torrents', methods=['GET'])
    def get_stale_torrents():
        if not wanted_search:
            return jsonify({'success': False, 'error': 'Wanted search unavailable'}), 404
        return jsonify({'success': True, 'items': wanted_search.get_stale()})

    @app.route('/api/wanted/search', methods=['POST'])
    def run_wanted_search():
        if not wanted_search:
            return jsonify({'success': False, 'error': 'Wanted search unavailable'}), 404
        data = request.json or {}
        result = wanted_search.search(
            album_ids=data.get('album_ids'),
            apply=bool(data.get('apply', False))
        )
        if result.get('already_running'):
            return jsonify(result), 409
        if result.get('queued'):
            return jsonify(result), 202
        if not result.get('success', True):
            return jsonify(result), 400
        return jsonify(result)

    @app.route('/api/stale-torrents/cleanup', methods=['POST'])
    def run_stale_cleanup():
        if not wanted_search:
            return jsonify({'success': False, 'error': 'Wanted search unavailable'}), 404
        data = request.json or {}
        result = wanted_search.cleanup_stale(
            record_ids=data.get('record_ids'),
            apply=bool(data.get('apply', False))
        )
        if result.get('already_running'):
            return jsonify(result), 409
        if result.get('queued'):
            return jsonify(result), 202
        return jsonify(result)

    @app.route('/api/wanted/cancel', methods=['POST'])
    def cancel_wanted_run():
        if not wanted_search:
            return jsonify({'success': False, 'error': 'Wanted search unavailable'}), 404
        kind = (request.json or {}).get('kind')
        cancelled = wanted_search.cancel_active(kind=kind)
        return jsonify({'success': True, 'cancelled': bool(cancelled)})

    @app.route('/api/wanted/status', methods=['GET'])
    def wanted_status():
        config = config_manager.get_config()
        active = wanted_search.get_active() if wanted_search else None
        # Live download progress changes faster than job phase boundaries;
        # merge it on read so a long search visibly advances in the UI.
        if active and download_manager is not None:
            try:
                run_job_id = active.get('run_job_id') if active else None
                getter = getattr(download_manager, 'get_download_progress', None)
                if run_job_id and callable(getter):
                    try:
                        snap = getter(run_job_id) or {}
                    except TypeError:
                        snap = getter() or {}
                else:
                    snap = getter() if callable(getter) else {}
                mapping = {
                    'status': 'download_status',
                    'source': 'download_source',
                    'attempts': 'download_attempts',
                    'pending': 'download_pending',
                    'candidate_index': 'download_candidate_current',
                    'candidate_total': 'download_candidate_total',
                }
                for source_key, target_key in mapping.items():
                    if source_key in snap:
                        active[target_key] = snap[source_key]
            except Exception:
                pass
        return jsonify({
            'success': True,
            'wanted_search_enabled': bool(config.get('wanted_search_enabled')),
            'stale_cleanup_enabled': bool(config.get('stale_cleanup_enabled')),
            'stale_cleanup_interval_hours': config.get('stale_cleanup_interval_hours', 6),
            'stale_cleanup_wait_minutes': config.get('stale_cleanup_wait_minutes', 10),
            'prefer_blissful_for_stale': bool(config.get('prefer_blissful_for_stale', True)),
            'gapfill_job_timeout_minutes': config.get('gapfill_job_timeout_minutes', 15),
            'stale_cleanup_remove_from_client': bool(config.get('stale_cleanup_remove_from_client', True)),
            'wanted_search_timeout_minutes': config.get('wanted_search_timeout_minutes', 10),
            'prefer_blissful_for_wanted': bool(config.get('prefer_blissful_for_wanted', True)),
            'active': active,
            'runs': (getattr(wanted_search, 'get_actives', lambda: {})()
                     if wanted_search else {}),
            'last_activity': (wanted_search.get_last_activity()
                              if wanted_search else None),
        })

    # ==================== SOURCES ROUTES ====================
    
    @app.route('/api/supported-sources', methods=['GET'])
    def get_supported_sources():
        """Get list of supported download sources from yt-dlp"""
        category = request.args.get('category', None)
        tier = request.args.get('tier', None)
        search_query = request.args.get('q', None)
        music_only = request.args.get('music_only', 'false').lower() == 'true'
        
        result = sources_api.get_supported_sources(category, tier, search_query, music_only)
        return jsonify(result)
    
    @app.route('/api/sources/search', methods=['GET'])
    def search_sources():
        """Search for specific sources"""
        query = request.args.get('q', '')
        result = sources_api.search_sources(query)
        if not result['success']:
            return jsonify(result), 400
        return jsonify(result)
    
    @app.route('/api/sources/stats', methods=['GET'])
    def get_source_stats():
        """Get statistics about available sources"""
        return jsonify(sources_api.get_source_stats())
    
    @app.route('/api/sources/categories', methods=['GET'])
    def get_source_categories():
        """Get available source categories"""
        return jsonify(sources_api.get_source_categories())
    
    # ==================== SYSTEM UTILITIES ====================
    
    @app.route('/api/ytdlp/version', methods=['GET'])
    def get_ytdlp_version():
        """Get current yt-dlp version"""
        return jsonify(system_utils.get_ytdlp_version())
    
    @app.route('/api/ytdlp/upgrade', methods=['POST'])
    def upgrade_ytdlp():
        """Upgrade yt-dlp to latest version"""
        result = system_utils.upgrade_ytdlp()
        if not result['success']:
            return jsonify(result), 500
        return jsonify(result)
    
    @app.route('/api/system/info', methods=['GET'])
    def get_system_info():
        """Get system information"""
        return jsonify(system_utils.get_system_info())
    
    @app.route('/userscript')
    def serve_userscript():
        """Serve the userscript file with customized server URL and Lidarr URL"""
        server_url = request.host_url.rstrip('/')
        script_content, error = system_utils.generate_userscript(server_url)
        
        if error:
            return jsonify({'error': 'Failed to load userscript'}), 500
        
        response = Response(
            script_content,
            mimetype='text/javascript',
            headers={
                'Content-Disposition': 'inline; filename="blissful-lidarr.user.js"',
                'Content-Type': 'text/javascript; charset=utf-8',
                'Cache-Control': 'no-cache',
                'Access-Control-Allow-Origin': '*'
            }
        )
        
        return response
    

    # ==================== DOCUMENTATION ROUTES ====================
    
    @app.route('/api/docs/<doc_name>', methods=['GET'])
    def get_documentation(doc_name):
        """Serve markdown documentation files."""
        from pathlib import Path

        # Only flat file names are accepted; reject separators/dot segments
        # before building paths. This is defense in depth for encoded payloads.
        safe_name = doc_name.replace('..', '').replace('/', '').replace('\\', '')
        if (not safe_name or safe_name in ('.', '..')
                or '\x00' in safe_name or '/' in safe_name or '\\' in safe_name):
            return jsonify({'success': False, 'error': 'Documentation file not found'}), 404

        # Only accept docs/guides when it resolves to a real child of docs/.
        # Otherwise a planted symlink could widen the allowed parents and turn
        # the docs endpoint into a read oracle for files outside the tree.
        guides_dir = DOCS_ROOT / 'guides'
        try:
            guides_resolved = guides_dir.resolve(strict=False)
        except (OSError, RuntimeError):
            guides_resolved = None
        allowed_parents = {DOCS_ROOT}
        if (guides_resolved is not None
                and guides_resolved.parent == DOCS_ROOT):
            allowed_parents.add(guides_resolved)

        candidates = [DOCS_ROOT / f'{safe_name}.md']
        if guides_resolved is not None and guides_resolved.parent == DOCS_ROOT:
            candidates.append(guides_resolved / f'{safe_name}.md')
        if safe_name == 'README':
            candidates.append(DOCS_ROOT / 'README.md')
        docs_path = None
        for candidate in candidates:
            try:
                resolved = candidate.resolve(strict=False)
            except OSError:
                continue
            if resolved.parent not in allowed_parents and not (
                safe_name == 'README' and resolved.parent == DOCS_ROOT
            ):
                continue
            if resolved.is_file():
                docs_path = resolved
                break

        if not docs_path:
            return jsonify({'success': False, 'error': 'Documentation file not found'}), 404

        try:
            content = docs_path.read_text(encoding='utf-8')
            return Response(
                content,
                mimetype='text/plain; charset=utf-8',
                headers={'Cache-Control': 'public, max-age=300'}
            )
        except Exception:
            logger.exception("Error reading documentation file")
            # Do not echo paths or exception text.
            return jsonify({'success': False,
                            'error': 'Unable to read documentation'}), 500
