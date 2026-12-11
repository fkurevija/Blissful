"""Login throttling: shared SQLite state and proxy-trust behavior."""

import sys
from pathlib import Path

import pytest

APP_DIR = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(APP_DIR))

import extend.login_throttle as throttle_module  # noqa: E402
from flask import Flask  # noqa: E402

from extend.auth import install_auth  # noqa: E402
from extend.config_manager import ConfigManager  # noqa: E402
from extend.routes import register_routes  # noqa: E402

TOKEN = 'throttle-token-' + 'x' * 40


class _Stub:
    def __init__(self, *args, **kwargs):
        pass

    def __getattr__(self, name):
        return lambda *args, **kwargs: {}


class _SystemUtils:
    def check_runtime_health(self):
        return {}


def _make_app(tmp_path, monkeypatch, *, auth=True):
    if auth:
        monkeypatch.setenv('BLISSFUL_AUTH_TOKEN', TOKEN)
    else:
        monkeypatch.delenv('BLISSFUL_AUTH_TOKEN', raising=False)
    monkeypatch.setenv('BLISSFUL_LOGIN_THROTTLE_DB',
                       str(tmp_path / 'throttle.sqlite3'))
    cfg = ConfigManager(config_file=str(tmp_path / 'config.json'))
    app = Flask(__name__, template_folder=str(APP_DIR / 'templates'))
    install_auth(app, cfg)
    register_routes(
        app=app,
        config_manager=cfg,
        lidarr_client=_Stub,
        download_manager=_Stub(),
        audio_converter=_Stub(),
        source_manager=_Stub(),
        auth_manager=_Stub(),
        request_manager=_Stub(),
        album_manager=_Stub(),
        track_manager=_Stub(),
        sources_api=_Stub(),
        system_utils=_SystemUtils(),
        job_manager=None,
    )
    return app


def _login(client, token, ip='10.0.0.1'):
    return client.post('/api/login', json={'token': token},
                       environ_base={'REMOTE_ADDR': ip})


def test_login_is_throttled_after_ten_failures(tmp_path, monkeypatch):
    app = _make_app(tmp_path, monkeypatch)
    with app.test_client() as client:
        for _ in range(10):
            assert _login(client, 'wrong').status_code == 401
        blocked = _login(client, 'wrong')
        assert blocked.status_code == 429
        assert int(blocked.headers['Retry-After']) > 0
        # A correct token is also rejected while the key is locked.
        assert _login(client, TOKEN).status_code == 429


def test_login_throttle_is_per_client_ip(tmp_path, monkeypatch):
    app = _make_app(tmp_path, monkeypatch)
    with app.test_client() as client:
        for _ in range(10):
            assert _login(client, 'wrong', ip='10.0.0.1').status_code == 401
        assert _login(client, 'wrong', ip='10.0.0.1').status_code == 429
        assert _login(client, TOKEN, ip='10.0.0.2').status_code == 200


def test_forwarded_for_is_ignored_without_trusted_proxy(tmp_path, monkeypatch):
    monkeypatch.delenv('BLISSFUL_TRUST_PROXY', raising=False)
    app = _make_app(tmp_path, monkeypatch)
    with app.test_client() as client:
        for _ in range(10):
            assert _login(client, 'wrong').status_code == 401
        # A spoofed forwarding header must not create a fresh bucket.
        blocked = client.post('/api/login', json={'token': 'wrong'},
                              headers={'X-Forwarded-For': '203.0.113.9'},
                              environ_base={'REMOTE_ADDR': '10.0.0.1'})
        assert blocked.status_code == 429


def test_forwarded_for_is_trusted_when_configured(tmp_path, monkeypatch):
    monkeypatch.setenv('BLISSFUL_TRUST_PROXY', '1')
    app = _make_app(tmp_path, monkeypatch)
    with app.test_client() as client:
        for _ in range(10):
            assert _login(client, 'wrong').status_code == 401
        # With a trusted proxy, each forwarded client gets its own bucket.
        other = client.post('/api/login', json={'token': TOKEN},
                            headers={'X-Forwarded-For': '203.0.113.9'},
                            environ_base={'REMOTE_ADDR': '10.0.0.1'})
        assert other.status_code == 200


def test_successful_login_resets_failure_counter(tmp_path, monkeypatch):
    app = _make_app(tmp_path, monkeypatch)
    with app.test_client() as client:
        for _ in range(9):
            assert _login(client, 'wrong').status_code == 401
        assert _login(client, TOKEN).status_code == 200
        for _ in range(9):
            assert _login(client, 'wrong').status_code == 401
        assert _login(client, 'wrong').status_code == 401


def test_throttle_state_is_shared_across_app_instances(tmp_path, monkeypatch):
    first = _make_app(tmp_path, monkeypatch)
    second = _make_app(tmp_path, monkeypatch)
    with first.test_client() as client:
        for _ in range(10):
            assert _login(client, 'wrong').status_code == 401
    with second.test_client() as client:
        # A second worker/process must see the first worker's failures.
        assert _login(client, TOKEN).status_code == 429


def test_sqlite_throttle_window_resets_after_fifteen_minutes(tmp_path, monkeypatch):
    now = [1_000_000.0]
    monkeypatch.setattr(throttle_module.time, 'time', lambda: now[0])
    throttle = throttle_module.LoginThrottle(tmp_path / 'throttle.sqlite3')
    key = '203.0.113.10'

    for _ in range(9):
        throttle.record_failure(key)
    now[0] += throttle_module.WINDOW_SECONDS + 1
    for _ in range(9):
        throttle.record_failure(key)

    # Nine failures in the new window must not inherit the old window's count.
    allowed, retry_after = throttle.check(key)
    assert allowed is True
    assert retry_after == 0


def test_sqlite_lock_expiry_resets_counter(tmp_path, monkeypatch):
    now = [2_000_000.0]
    monkeypatch.setattr(throttle_module.time, 'time', lambda: now[0])
    throttle = throttle_module.LoginThrottle(tmp_path / 'throttle.sqlite3')
    key = '203.0.113.11'

    for _ in range(throttle_module.MAX_FAILURES):
        throttle.record_failure(key)
    assert throttle.check(key)[0] is False

    now[0] += throttle_module.LOCK_SECONDS + 1
    allowed, retry_after = throttle.check(key)
    assert allowed is True
    assert retry_after == 0


def test_meta_tronome_test_requires_allowlist_when_auth_disabled(
        tmp_path, monkeypatch):
    monkeypatch.delenv('META_TRONOME_ALLOWED_HOSTS', raising=False)
    app = _make_app(tmp_path, monkeypatch, auth=False)
    with app.test_client() as client:
        resp = client.post(
            '/api/test-meta-tronome',
            json={'url': 'http://127.0.0.1:1234/health'},
        )
        assert resp.status_code == 403
        assert 'ALLOWED_HOSTS' in resp.get_json()['error']
