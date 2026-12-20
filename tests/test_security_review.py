"""Regression tests for the Blissful security review (2026-12-10)."""

import json
import os
import sys
from pathlib import Path

import pytest

APP_DIR = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(APP_DIR))

from flask import Flask  # noqa: E402

from extend.auth import install_auth  # noqa: E402
from extend.config_manager import ConfigManager  # noqa: E402
from extend.download_manager import DownloadManager  # noqa: E402
from extend.routes import register_routes  # noqa: E402
from extend.system_utils import SystemUtils  # noqa: E402

TOKEN = 'review-token-review-token-review-token-review-token'


class _Stub:
    def __init__(self, *args, **kwargs):
        pass

    def __getattr__(self, name):
        return lambda *args, **kwargs: {}


class _SystemUtils:
    def check_runtime_health(self):
        return {'js_runtime_available': False, 'pot_provider_reachable': False}

    def generate_userscript(self, server_url):
        return ('// test userscript\nauthToken: "x"', None)


def _app(tmp_path, config_manager, download_manager=None, job_manager=None):
    app = Flask(__name__, template_folder=str(APP_DIR / 'templates'))
    install_auth(app, config_manager)
    register_routes(
        app=app,
        config_manager=config_manager,
        lidarr_client=_Stub,
        download_manager=download_manager or _Stub(),
        audio_converter=_Stub(),
        source_manager=_Stub(),
        auth_manager=_Stub(),
        request_manager=_Stub(),
        album_manager=_Stub(),
        track_manager=_Stub(),
        sources_api=_Stub(),
        system_utils=_SystemUtils(),
        job_manager=job_manager,
    )
    return app


def test_pages_do_not_contain_token_and_session_login_works(tmp_path, monkeypatch):
    monkeypatch.setenv('BLISSFUL_AUTH_TOKEN', TOKEN)
    cfg = ConfigManager(config_file=str(tmp_path / 'config.json'))
    app = _app(tmp_path, cfg)
    with app.test_client() as client:
        page = client.get('/')
        assert page.status_code == 200
        assert TOKEN.encode() not in page.data

        assert client.get('/api/config').status_code == 401
        assert client.post('/api/login', json={'token': 'wrong'}).status_code == 401
        login = client.post('/api/login', json={'token': TOKEN})
        assert login.status_code == 200
        assert client.get('/api/config').status_code == 200
        assert client.get('/api/auth/status').get_json()['authenticated'] is True
        set_cookie = login.headers.get('Set-Cookie', '')
        assert 'HttpOnly' in set_cookie
        assert 'SameSite=Lax' in set_cookie
        assert TOKEN not in set_cookie
        assert client.post('/api/logout').status_code == 200
        assert client.get('/api/config').status_code == 401


def test_session_is_invalidated_by_token_rotation(tmp_path, monkeypatch):
    monkeypatch.setenv('BLISSFUL_AUTH_TOKEN', TOKEN)
    cfg = ConfigManager(config_file=str(tmp_path / 'config.json'))
    app = _app(tmp_path, cfg)
    rotated = 'rotated-token-' + 'x' * 40
    with app.test_client() as client:
        assert client.post('/api/login', json={'token': TOKEN}).status_code == 200
        assert client.get('/api/config').status_code == 200
        monkeypatch.setenv('BLISSFUL_AUTH_TOKEN', rotated)
        # The old cookie must not survive a token rotation.
        assert client.get('/api/config').status_code == 401


def test_auth_response_does_not_expose_provider_access_token(tmp_path, monkeypatch):
    monkeypatch.setenv('BLISSFUL_AUTH_TOKEN', TOKEN)
    cfg = ConfigManager(config_file=str(tmp_path / 'config.json'))

    class AuthManager:
        def authenticate_jellyfin(self, username, password):
            return {'success': True, 'access_token': 'provider-token',
                    'username': 'user', 'status_code': 200}

    app = Flask(__name__, template_folder=str(APP_DIR / 'templates'))
    install_auth(app, cfg)
    register_routes(
        app=app, config_manager=cfg, lidarr_client=_Stub,
        download_manager=_Stub(), audio_converter=_Stub(), source_manager=_Stub(),
        auth_manager=AuthManager(), request_manager=_Stub(),
        album_manager=_Stub(), track_manager=_Stub(), sources_api=_Stub(),
        system_utils=_SystemUtils(), job_manager=None,
    )
    with app.test_client() as client:
        r = client.post('/api/auth/jellyfin', json={'username': 'u', 'password': 'p'},
                        headers={'X-Blissful-Token': TOKEN})
    assert r.status_code == 200
    assert 'access_token' not in r.get_json()
    assert 'provider-token' not in r.get_data(as_text=True)


def test_docs_route_requires_token_and_does_not_leak_paths(tmp_path, monkeypatch):
    monkeypatch.setenv('BLISSFUL_AUTH_TOKEN', TOKEN)
    cfg = ConfigManager(config_file=str(tmp_path / 'config.json'))
    app = _app(tmp_path, cfg)
    with app.test_client() as client:
        assert client.get('/api/docs/README').status_code == 401
        r = client.get('/api/docs/README', headers={'X-Blissful-Token': TOKEN})
        assert r.status_code == 200
        assert b'Blissful' in r.data
        r = client.get('/api/docs/does-not-exist',
                       headers={'X-Blissful-Token': TOKEN})
        assert r.status_code == 404
        body = r.get_data(as_text=True)
        assert str(tmp_path) not in body
        assert 'config.json' not in body


def test_probe_endpoints_reject_non_object_json(tmp_path, monkeypatch):
    monkeypatch.setenv('BLISSFUL_AUTH_TOKEN', TOKEN)
    cfg = ConfigManager(config_file=str(tmp_path / 'config.json'))
    app = _app(tmp_path, cfg)
    with app.test_client() as client:
        headers = {'X-Blissful-Token': TOKEN}
        assert client.post('/api/test-meta-tronome', json=[1, 2],
                          headers=headers).status_code == 400
        assert client.post('/api/test-lidarr', json=[1, 2],
                          headers=headers).status_code == 400
        assert client.post('/api/lidarr-paths', json=[1, 2],
                          headers=headers).status_code == 400


@pytest.mark.skipif(os.name == 'nt', reason='POSIX permission bits only')
def test_config_file_is_owner_only(tmp_path):
    cfg = ConfigManager(config_file=str(tmp_path / 'config.json'))
    assert cfg.save_config({'quality': 'flac'}) is True
    mode = (tmp_path / 'config.json').stat().st_mode & 0o777
    assert mode == 0o600


def test_config_save_rejects_short_or_cleared_token(tmp_path):
    cfg = ConfigManager(config_file=str(tmp_path / 'config.json'))
    cfg.config['auth_token'] = 'x' * 32
    assert cfg.save_config({'auth_token': 'short'}) is False
    assert cfg.save_config({'auth_token': ''}) is False
    full = dict(cfg.config)
    full['quality'] = 'flac'
    assert cfg.save_config(full) is True


def test_userscript_requires_auth_but_accepts_session(tmp_path, monkeypatch):
    monkeypatch.setenv('BLISSFUL_AUTH_TOKEN', TOKEN)
    cfg = ConfigManager(config_file=str(tmp_path / 'config.json'))
    app = _app(tmp_path, cfg)
    with app.test_client() as client:
        assert client.get('/userscript').status_code == 401
        assert client.get('/userscript', headers={'X-Blissful-Token': TOKEN}).status_code == 200
        assert client.post('/api/login', json={'token': TOKEN}).status_code == 200
        assert client.get('/userscript').status_code == 200


def test_config_rejects_short_or_empty_token_downgrade(tmp_path, monkeypatch):
    monkeypatch.setenv('BLISSFUL_AUTH_TOKEN', TOKEN)
    cfg = ConfigManager(config_file=str(tmp_path / 'config.json'))
    app = _app(tmp_path, cfg)
    headers = {'X-Blissful-Token': TOKEN}
    with app.test_client() as client:
        # Short token while auth is already enabled.
        r = client.post('/api/config', json={'auth_token': 'short'}, headers=headers)
        assert r.status_code == 400
        assert 'at least 32' in r.get_json()['error']
        # Empty token cannot clear an enabled token.
        r = client.post('/api/config', json={'auth_token': ''}, headers=headers)
        assert r.status_code == 400
        assert 'already set' in r.get_json()['error']
        # Non-object JSON is rejected before any handler.
        r = client.post('/api/config', json=[1, 2, 3], headers=headers)
        assert r.status_code == 400


def test_target_path_outside_allowed_roots_is_rejected(tmp_path):
    allowed = tmp_path / 'allowed'
    allowed.mkdir()
    manager = DownloadManager(
        download_dir=str(tmp_path / 'downloads'),
        allowed_target_roots=[str(allowed)],
    )
    source = tmp_path / 'source.mp3'
    source.write_bytes(b'x')

    with pytest.raises(ValueError, match='outside'):
        manager.move_to_target(str(source), str(tmp_path / 'evil.mp3'))
    assert source.exists()

    # A path under the allowlist still works.
    target = allowed / 'Artist' / 'Album' / '01 - Track.mp3'
    moved = manager.move_to_target(str(source), str(target))
    assert Path(moved) == target
    assert not source.exists()


def test_download_album_route_rejects_outside_target(tmp_path, monkeypatch):
    monkeypatch.setenv('BLISSFUL_AUTH_TOKEN', TOKEN)
    cfg = ConfigManager(config_file=str(tmp_path / 'config.json'))
    allowed = tmp_path / 'allowed'
    allowed.mkdir()
    manager = DownloadManager(
        download_dir=str(tmp_path / 'downloads'),
        allowed_target_roots=[str(allowed)],
    )
    app = _app(tmp_path, cfg, download_manager=manager)
    payload = {
        'artist': 'Artist',
        'album': 'Album',
        'tracks': [{'title': 'Track'}],
        'target_path': str(tmp_path / 'outside.mp3'),
    }
    with app.test_client() as client:
        r = client.post('/api/download-album', json=payload,
                        headers={'X-Blissful-Token': TOKEN})
    assert r.status_code == 400
    assert 'outside' in r.get_json()['error']


def test_download_track_route_rejects_outside_target(tmp_path, monkeypatch):
    monkeypatch.setenv('BLISSFUL_AUTH_TOKEN', TOKEN)
    cfg = ConfigManager(config_file=str(tmp_path / 'config.json'))
    allowed = tmp_path / 'allowed'
    allowed.mkdir()
    manager = DownloadManager(
        download_dir=str(tmp_path / 'downloads'),
        allowed_target_roots=[str(allowed)],
    )
    app = _app(tmp_path, cfg, download_manager=manager, job_manager=_Stub())
    payload = {
        'artist': 'Artist',
        'title': 'Track',
        'target_path': str(tmp_path / 'outside.mp3'),
    }
    with app.test_client() as client:
        r = client.post('/api/download-track', json=payload,
                        headers={'X-Blissful-Token': TOKEN})
    assert r.status_code == 400
    assert 'outside' in r.get_json()['error']


@pytest.mark.skipif(os.name == 'nt', reason='symlink creation needs privileges on Windows')
def test_docs_route_rejects_guides_symlink_escape(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    docs = tmp_path / 'docs'
    docs.mkdir()
    outside = tmp_path / 'outside'
    outside.mkdir()
    (outside / 'secret.md').write_text('TOP SECRET', encoding='utf-8')
    os.symlink(outside, docs / 'guides', target_is_directory=True)

    cfg = ConfigManager(config_file=str(tmp_path / 'config.json'))
    app = _app(tmp_path, cfg)
    with app.test_client() as client:
        r = client.get('/api/docs/secret',
                       headers={'X-Blissful-Token': TOKEN})
    assert r.status_code == 404
    assert b'TOP SECRET' not in r.data


def test_userscript_does_not_inject_lidarr_url(monkeypatch, tmp_path):
    cfg_file = tmp_path / 'config.json'
    cfg_file.write_text(json.dumps({
        'lidarr_url': 'http://localhost:8686\n// @match evil.example/*'
    }), encoding='utf-8')
    cfg = ConfigManager(config_file=str(cfg_file))
    script, error = SystemUtils(cfg).generate_userscript('http://blissful.local:7373')
    assert error is None
    assert 'evil.example' not in script
    assert '// @match        http://localhost:8686/*' in script


def test_request_card_uses_dom_not_innerhtml():
    source = (APP_DIR / 'templates' / 'request.html').read_text(encoding='utf-8-sig')
    start = source.index('function createArtistCard(artist)')
    end = source.index('async function requestArtist', start)
    card = source[start:end]
    assert 'innerHTML' not in card
    assert 'textContent' in card
def test_allowed_target_roots_default_and_validation(tmp_path):
    cfg = ConfigManager(config_file=str(tmp_path / 'config.json'))
    assert cfg.get_setting('allowed_target_roots') == ['/downloads', '/media/Music']
    assert cfg.validate_submission(
        {'allowed_target_roots': ['/downloads', '/media/Music']}) is None
    for bad in (['/'], ['//'], ['relative/path'], []):
        assert cfg.validate_submission({'allowed_target_roots': bad}) is not None
    assert cfg.save_config({'allowed_target_roots': ['/custom/library']}) is True
    assert cfg.get_setting('allowed_target_roots') == ['/custom/library']
    disk = json.loads(cfg.config_file.read_text())
    assert disk['allowed_target_roots'] == ['/custom/library']


def test_allowed_target_roots_env_is_authoritative_and_not_persisted(tmp_path, monkeypatch):
    monkeypatch.setenv(
        'BLISSFUL_ALLOWED_TARGET_ROOTS',
        json.dumps(['/custom/library']),
    )
    cfg = ConfigManager(config_file=str(tmp_path / 'config.json'))
    assert cfg.get_setting('allowed_target_roots') == ['/custom/library']
    assert cfg.save_config({'allowed_target_roots': ['/etc']}) is True
    assert cfg.get_setting('allowed_target_roots') == ['/custom/library']
    disk = json.loads(cfg.config_file.read_text())
    assert 'allowed_target_roots' not in disk


def test_invalid_allowed_roots_fail_closed(tmp_path, monkeypatch):
    monkeypatch.setenv('BLISSFUL_ALLOWED_TARGET_ROOTS', 'relative/path')
    cfg = ConfigManager(config_file=str(tmp_path / 'config.json'))
    assert cfg.get_setting('allowed_target_roots') == ['']
    with pytest.raises(ValueError):
        DownloadManager(
            download_dir=str(tmp_path / 'downloads'),
            allowed_target_roots=cfg.get_setting('allowed_target_roots'),
        )
    with pytest.raises(ValueError):
        DownloadManager(
            download_dir=str(tmp_path / 'downloads'),
            allowed_target_roots=['/'],
        )


def test_allowed_roots_ui_is_exposed():
    js = (APP_DIR / 'static/js/config.js').read_text()
    assert "{ key: 'allowed_target_roots'" in js
    assert "case 'list'" in js
    html = (APP_DIR / 'templates/tabs/path_tab.html').read_text()
    assert 'id="allowedTargetRoots"' in html
    css = (APP_DIR / 'static/style.css').read_text()
    assert '.allowed-roots textarea' in css


def test_allowed_roots_env_added_after_load_is_not_persisted(tmp_path, monkeypatch):
    cfg = ConfigManager(config_file=str(tmp_path / 'config.json'))
    monkeypatch.setenv('BLISSFUL_ALLOWED_TARGET_ROOTS', json.dumps(['/custom/library']))
    assert cfg.save_config({'quality': '192k'}) is True
    disk = json.loads(cfg.config_file.read_text())
    assert 'allowed_target_roots' not in disk
    assert cfg.get_setting('allowed_target_roots') == ['/custom/library']


def test_invalid_configured_allowed_roots_fail_closed(tmp_path):
    cfg_file = tmp_path / 'config.json'
    cfg_file.write_text(json.dumps({'allowed_target_roots': ['/']}), encoding='utf-8')
    cfg = ConfigManager(config_file=str(cfg_file))
    with pytest.raises(ValueError):
        DownloadManager(
            download_dir=str(tmp_path / 'downloads'),
            allowed_target_roots=cfg.get_setting('allowed_target_roots'),
        )


def test_userscript_no_cors_wildcard(tmp_path, monkeypatch):
    """The userscript embeds the API token; it must not be fetchable cross-origin."""
    monkeypatch.setenv('BLISSFUL_AUTH_TOKEN', TOKEN)
    cfg = ConfigManager(config_file=str(tmp_path / 'config.json'))
    app = _app(tmp_path, cfg)
    with app.test_client() as client:
        r = client.get('/userscript', headers={'X-Blissful-Token': TOKEN})
        assert r.status_code == 200
        headers = {k.lower(): v for k, v in r.headers}
        assert 'access-control-allow-origin' not in headers


def test_test_lidarr_rejects_non_allowed_url_without_auth(tmp_path, monkeypatch):
    """When auth is disabled, /api/test-lidarr must not probe arbitrary URLs."""
    monkeypatch.delenv('BLISSFUL_AUTH_TOKEN', raising=False)
    cfg = ConfigManager(config_file=str(tmp_path / 'config.json'))
    # saved lidarr_url is set to the internal one
    cfg.config['lidarr_url'] = 'http://192.168.1.50:8686'
    cfg.config['lidarr_api_key'] = 'x' * 32
    cfg.save_config(dict(cfg.config))
    app = _app(tmp_path, cfg)
    with app.test_client() as client:
        # Different URL than saved, no auth, no allowlist -> rejected
        r = client.post('/api/test-lidarr',
                        json={'lidarr_url': 'http://169.254.169.254/latest/meta-data/',
                              'lidarr_api_key': 'x' * 32})
        assert r.status_code == 400
        assert 'allowed' in r.get_data(as_text=True).lower()


def test_test_lidarr_allows_saved_url_without_auth(tmp_path, monkeypatch):
    """When auth is disabled, the configured saved Lidarr URL may still be probed."""
    monkeypatch.delenv('BLISSFUL_AUTH_TOKEN', raising=False)
    cfg = ConfigManager(config_file=str(tmp_path / 'config.json'))
    cfg.config['lidarr_url'] = 'http://192.168.1.50:8686'
    cfg.config['lidarr_api_key'] = 'x' * 32
    cfg.save_config(dict(cfg.config))
    app = _app(tmp_path, cfg)
    with app.test_client() as client:
        r = client.post('/api/test-lidarr',
                        json={'lidarr_url': 'http://192.168.1.50:8686',
                              'lidarr_api_key': 'x' * 32})
        # 200/202 expected from stub; not 400/500
        assert r.status_code in (200, 202)
