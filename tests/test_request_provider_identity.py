"""Request submission must use the provider-verified session identity."""

import sys
from pathlib import Path

import pytest

APP_DIR = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(APP_DIR))

from flask import Flask  # noqa: E402

from extend.auth import install_auth  # noqa: E402
from extend.config_manager import ConfigManager  # noqa: E402
from extend.routes import register_routes  # noqa: E402

TOKEN = 'request-token-' + 'x' * 40


class _Stub:
    def __init__(self, *args, **kwargs):
        pass

    def __getattr__(self, name):
        return lambda *args, **kwargs: {}


class _AuthManager:
    def authenticate_jellyfin(self, username, password):
        return {
            'success': True,
            'username': 'verified-user',
            'user_id': '42',
            'status_code': 200,
        }


class _AuthManagerFirstThenNoId:
    def __init__(self):
        self.calls = 0

    def authenticate_jellyfin(self, username, password):
        self.calls += 1
        return {
            'success': True,
            'username': 'verified-user',
            'user_id': '42' if self.calls == 1 else None,
            'status_code': 200,
        }


class _RequestManager:
    def __init__(self):
        self.calls = []

    def add_artist_request(self, artist_data, username, monitored):
        self.calls.append((artist_data, username, monitored))
        return {'success': True}


def _app(tmp_path, auth_manager=None):
    cfg = ConfigManager(config_file=str(tmp_path / 'config.json'))
    app = Flask(__name__, template_folder=str(APP_DIR / 'templates'))
    install_auth(app, cfg)
    requests = _RequestManager()
    register_routes(
        app=app,
        config_manager=cfg,
        lidarr_client=_Stub,
        download_manager=_Stub(),
        audio_converter=_Stub(),
        source_manager=_Stub(),
        auth_manager=auth_manager or _AuthManager(),
        request_manager=requests,
        album_manager=_Stub(),
        track_manager=_Stub(),
        sources_api=_Stub(),
        system_utils=_Stub(),
        job_manager=None,
    )
    return app, requests


def test_request_without_provider_login_is_rejected(tmp_path):
    app, requests = _app(tmp_path)
    with app.test_client() as client:
        response = client.post(
            '/api/request/add',
            json={'artist': {'artistName': 'Someone'},
                  'monitored': False,
                  'username': 'spoofed'},
            headers={'X-Blissful-Token': TOKEN},
        )
    assert response.status_code == 403
    assert requests.calls == []


def test_request_uses_provider_identity_not_client_username(tmp_path):
    app, requests = _app(tmp_path)
    with app.test_client() as client:
        login = client.post(
            '/api/auth/jellyfin',
            json={'username': 'real', 'password': 'pw'},
            headers={'X-Blissful-Token': TOKEN},
        )
        assert login.status_code == 200
        response = client.post(
            '/api/request/add',
            json={'artist': {'artistName': 'Someone'},
                  'monitored': False,
                  'username': 'spoofed'},
        )
    assert response.status_code == 200
    assert len(requests.calls) == 1
    _, username, monitored = requests.calls[0]
    assert username == 'verified-user'
    assert monitored is False


def test_request_logout_clears_provider_identity(tmp_path):
    app, requests = _app(tmp_path)
    with app.test_client() as client:
        login = client.post(
            '/api/auth/jellyfin',
            json={'username': 'real', 'password': 'pw'},
            headers={'X-Blissful-Token': TOKEN},
        )
        assert login.status_code == 200
        assert client.post(
            '/api/request/add',
            json={'artist': {'artistName': 'Someone'}, 'monitored': False},
        ).status_code == 200

        logout = client.post('/api/request/logout')
        assert logout.status_code == 200

        response = client.post(
            '/api/request/add',
            json={'artist': {'artistName': 'Someone'}, 'monitored': False},
        )
    assert response.status_code == 403
    assert len(requests.calls) == 1


def test_request_logout_clears_stale_provider_user_id(tmp_path):
    app, requests = _app(tmp_path, _AuthManagerFirstThenNoId())
    with app.test_client() as client:
        first = client.post(
            '/api/auth/jellyfin',
            json={'username': 'real', 'password': 'pw'},
            headers={'X-Blissful-Token': TOKEN},
        )
        assert first.status_code == 200
        with client.session_transaction() as sess:
            assert sess.get('provider_user_id') == '42'

        second = client.post(
            '/api/auth/jellyfin',
            json={'username': 'real', 'password': 'pw'},
            headers={'X-Blissful-Token': TOKEN},
        )
        assert second.status_code == 200
        with client.session_transaction() as sess:
            assert sess.get('provider_user') == 'verified-user'
            assert 'provider_user_id' not in sess


def test_request_page_logout_calls_server_logout():
    template = (APP_DIR / 'templates/request.html').read_text(encoding='utf-8')
    start = template.index('async function logout()')
    end = template.index('function handleSearchKeypress', start)
    assert "/api/request/logout" in template[start:end]
