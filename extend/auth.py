"""Opt-in API token authentication for Blissful.

The token is disabled by default. When enabled (config key ``auth_token`` or
``BLISSFUL_AUTH_TOKEN``) every ``/api/`` route except the health check, auth
status, login and logout requires it. The web UI exchanges the token at
``/api/login`` for an HttpOnly/SameSite session cookie and uses that for
same-origin calls. ``/userscript`` also requires the token or a session cookie
so the token cannot be harvested from a public script URL.
"""

import functools
import hmac
import hashlib
import logging
import os
from datetime import timedelta
from urllib.parse import urlparse

from flask import jsonify, request, session

logger = logging.getLogger(__name__)

# Tokens shorter than this are treated as misconfigured. They cannot unlock
# the API or create a session, and the web UI cannot log in; the process logs
# a critical error so the operator notices instead of silently running open.
MIN_AUTH_TOKEN_LENGTH = 32

# These remain reachable without a token even when auth is enabled.
PUBLIC_PATHS = {'/api/health', '/api/auth/status', '/api/login', '/api/logout'}


def get_token(config_manager):
    """Return the configured token (environment wins over config.json)."""
    env_token = os.environ.get('BLISSFUL_AUTH_TOKEN', '')
    if env_token:
        return env_token
    return str(config_manager.get_setting('auth_token', '') or '')


def is_enabled(config_manager):
    return bool(get_token(config_manager))


def presented_token():
    """Read the token from standard or Blissful-specific request headers."""
    header = request.headers.get('Authorization', '')
    if header.startswith('Bearer '):
        return header[7:].strip()
    if header:
        return header.strip()
    return request.headers.get('X-Blissful-Token', '').strip()


def token_is_valid(config_manager):
    expected = get_token(config_manager)
    if not expected:
        return True
    if len(expected) < MIN_AUTH_TOKEN_LENGTH:
        # A short token is a configuration error, not a credential. Refuse it
        # rather than falling back to an unauthenticated service.
        logger.critical("Refusing API token shorter than %d characters", MIN_AUTH_TOKEN_LENGTH)
        return False
    presented = presented_token()
    if not presented:
        return False
    return hmac.compare_digest(presented, expected)


def _token_version(config_manager):
    """Fingerprint the current token so rotation invalidates old sessions.

    The Flask secret may be stable (from ``SECRET_KEY``), but the token is
    still a credential: a rotated token must not leave the old cookie usable.
    """
    expected = get_token(config_manager)
    if not expected:
        return ''
    return hashlib.sha256(expected.encode('utf-8')).hexdigest()


def session_authenticated(config_manager):
    """True when the signed session cookie is valid for the current token."""
    return (session.get('authenticated') is True
            and session.get('token_version') == _token_version(config_manager))


def login_with_token(token, config_manager):
    """Create a session from the API token. Returns False on any failure."""
    expected = get_token(config_manager)
    if not expected or len(expected) < MIN_AUTH_TOKEN_LENGTH:
        return False
    if not isinstance(token, str) or not hmac.compare_digest(token, expected):
        return False
    session.clear()
    session['authenticated'] = True
    session['token_version'] = _token_version(config_manager)
    session.permanent = True
    return True


def logout_session():
    session.clear()


def is_same_origin_request():
    """True for requests with no Origin header or an Origin matching the host.

    The bundled UI runs on the same origin and therefore needs no token. Every
    cross-origin request (including a browser page trying to call Blissful from
    another site) must carry the token. This is what blocks drive-by config
    changes while keeping the local web UI usable.
    """
    origin = request.headers.get('Origin')
    if not origin:
        return True
    return urlparse(origin).netloc.lower() == request.host.lower()


def require_token(config_manager):
    """Decorator for an individual route; prefer install_auth() for the app."""

    def decorator(view):
        @functools.wraps(view)
        def wrapper(*args, **kwargs):
            if not token_is_valid(config_manager):
                logger.warning("Rejected unauthenticated request to %s", request.path)
                return jsonify({'success': False, 'error': 'Invalid or missing API token'}), 401
            return view(*args, **kwargs)

        return wrapper

    return decorator


def install_auth(app, config_manager):
    """Install global API gate plus the signed session used by the web UI."""

    token = get_token(config_manager)
    if token:
        if not app.config.get('SECRET_KEY'):
            app.config['SECRET_KEY'] = hashlib.sha256(
                ('blissful-session:' + token).encode()
            ).hexdigest()
    elif not app.config.get('SECRET_KEY'):
        app.config['SECRET_KEY'] = os.urandom(32)
    app.config.setdefault('SESSION_COOKIE_HTTPONLY', True)
    if not app.config.get('SESSION_COOKIE_SAMESITE'):
        app.config['SESSION_COOKIE_SAMESITE'] = 'Lax'
    app.config.setdefault(
        'SESSION_COOKIE_SECURE',
        os.environ.get('BLISSFUL_COOKIE_SECURE', '').lower() in ('1', 'true', 'yes', 'on'),
    )
    app.config.setdefault('PERMANENT_SESSION_LIFETIME', timedelta(hours=12))

    @app.before_request
    def _security_gate():
        # Reject non-object JSON bodies before they reach a handler. Empty
        # bodies are allowed for endpoints that take no input (e.g. /userscript
        # login start) and are handled by those handlers.
        if request.method in ('POST', 'PUT', 'PATCH') and request.path.startswith('/api/'):
            if request.content_length not in (None, 0):
                body = request.get_json(silent=True)
                if body is None:
                    return jsonify({'success': False,
                                    'error': 'Expected a JSON object body'}), 415
                if not isinstance(body, dict):
                    return jsonify({'success': False,
                                    'error': 'Expected a JSON object body'}), 400

        if request.path == '/userscript':
            if not is_enabled(config_manager):
                return None
            if token_is_valid(config_manager):
                return None
            if session_authenticated(config_manager) and is_same_origin_request():
                return None
            logger.warning("Rejected unauthenticated userscript request")
            return jsonify({'success': False, 'error': 'Authentication required'}), 401

        if not request.path.startswith('/api/'):
            return None
        if request.path in PUBLIC_PATHS:
            return None
        if not is_enabled(config_manager):
            return None
        if token_is_valid(config_manager):
            return None
        if session_authenticated(config_manager) and is_same_origin_request():
            return None
        logger.warning("Rejected unauthenticated request: %s %s",
                       request.method, request.path)
        return jsonify({'success': False, 'error': 'Authentication required'}), 401

    return app
