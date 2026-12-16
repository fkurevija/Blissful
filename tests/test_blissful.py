"""Focused regression tests for the M1-M3 backlog.

Run with:  python -m pytest tests -q
"""

import json
import logging
import os
import sys
from datetime import datetime, timezone
from pathlib import Path

import pytest

APP_DIR = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(APP_DIR))

from extend.config_manager import ConfigManager  # noqa: E402
from extend.download_manager import DownloadManager  # noqa: E402
from extend.wanted_search import WantedSearchService, SEARCH  # noqa: E402

from extend.audio_converter import AudioConverter  # noqa: E402
from extend.album_manager import AlbumManager  # noqa: E402
from extend.auth import install_auth  # noqa: E402
from extend.job_manager import JobManager  # noqa: E402
from extend.naming import render_track_filename  # noqa: E402
from extend.bandcamp_resolver import BandcampResolver  # noqa: E402


def test_config_defaults_include_runtime_keys_without_spotify_source():
    cfg = ConfigManager(config_file=str(Path(__file__).parent / 'missing-config.json')).get_config()
    assert cfg['auth_token'] == ''
    assert cfg['enable_pot_provider'] is True
    assert cfg['pot_provider_url'] == 'http://blissful-pot:4416'
    assert cfg['max_duration_deviation'] == 0.20
    assert all('spotify' not in str(p).lower() for p in cfg['source_priorities'])
    assert cfg['spotify_metadata_enabled'] is False


def test_save_persists_meta_tronome_settings(tmp_path):
    cm = ConfigManager(config_file=str(tmp_path / 'config.json'))
    saved = cm.save_config({
        'meta_tronome_enabled': True,
        'meta_tronome_url': 'http://meta-tronome-primary:8090/',
        'meta_tronome_urls': 'http://meta-tronome-secondary:8090',
        'meta_tronome_allowed_hosts': 'meta-tronome-primary,172.28.0.10',
    })
    assert saved
    cfg = cm.get_config()
    assert cfg['meta_tronome_enabled'] is True
    assert cfg['meta_tronome_url'] == 'http://meta-tronome-primary:8090'
    assert cfg['meta_tronome_urls'] == 'http://meta-tronome-secondary:8090'
    assert cfg['meta_tronome_allowed_hosts'] == 'meta-tronome-primary,172.28.0.10'


def test_save_persists_trackseerr_url(tmp_path):
    cm = ConfigManager(config_file=str(tmp_path / 'config.json'))
    saved = cm.save_config({'trackseerr_url': 'http://trackseerr:5250/'})
    assert saved
    assert cm.get_config()['trackseerr_url'] == 'http://trackseerr:5250'


def test_save_persists_trackseerr_login_credentials(tmp_path):
    cm = ConfigManager(config_file=str(tmp_path / 'config.json'))
    saved = cm.save_config({
        'trackseerr_url': 'http://trackseerr:5250/',
        'trackseerr_username': 'admin',
        'trackseerr_password': 'p@ss word ',
    })
    assert saved
    cfg = cm.get_config()
    assert cfg['trackseerr_username'] == 'admin'
    # The password is trimmed by the UI's generic secret reader; the config
    # manager itself must not add or remove whitespace beyond what is sent.
    assert cfg['trackseerr_password'] == 'p@ss word '


def test_test_trackseerr_logs_in_and_stores_user_id(monkeypatch, tmp_path):
    from flask import Flask
    from extend.routes import register_routes

    monkeypatch.setenv('BLISSFUL_AUTH_TOKEN', 'topsecret-topsecret-topsecret-topsecret')
    cfg = ConfigManager(config_file=str(tmp_path / 'config.json'))
    app = Flask(__name__, template_folder=str(Path(__file__).resolve().parents[1] / 'templates'))
    install_auth(app, cfg)

    class Stub:
        def __init__(self, *a, **k):
            pass

        def check_ffmpeg(self):
            return True

        def check_ytdlp(self):
            return True

        def check_runtime_health(self):
            return {'js_runtime_available': False, 'pot_provider_reachable': False}

    class FakeClient:
        def __init__(self, *a, **k):
            self.login_called = False

        def login(self):
            self.login_called = True
            return {'success': True,
                    'message': 'Logged in as admin',
                    'user': {'id': 42, 'username': 'admin'}}

        def test_connection(self):
            return {'success': True, 'message': 'Connected'}

        def get_root_folders(self):
            raise RuntimeError('404')

        def get_library_albums(self):
            return [{'path': '/music/Artist/Album'}]

    created = {}

    def fake_create(**kwargs):
        client = FakeClient()
        created['client'] = client
        created['kwargs'] = kwargs
        return client

    monkeypatch.setattr('extend.routes.create_trackseerr_client', fake_create)
    register_routes(
        app=app, config_manager=cfg, lidarr_client=Stub,
        download_manager=Stub(), audio_converter=Stub(), source_manager=Stub(),
        auth_manager=Stub(), request_manager=Stub(), album_manager=Stub(),
        track_manager=Stub(), sources_api=Stub(), system_utils=Stub(),
        job_manager=None,
    )
    token = 'topsecret-topsecret-topsecret-topsecret'
    headers = {'Authorization': 'Bearer ' + token}

    with app.test_client() as client:
        resp = client.post('/api/test-trackseerr', json={
            'trackseerr_url': 'http://trackseerr:5250',
            'trackseerr_username': 'admin',
            'trackseerr_password': 'secret',
        }, headers=headers)
        assert resp.status_code == 200
        data = resp.get_json()
        assert data['success']
        assert data['user_id'] == 42
        assert created['client'].login_called
        assert created['kwargs']['feed_token'] == ''
        saved_cfg = cfg.get_config()
        assert saved_cfg['trackseerr_user_id'] == 42
        assert saved_cfg['trackseerr_username'] == 'admin'
        assert saved_cfg['trackseerr_password'] == 'secret'

        # Library paths use the login session, not the old API key.
        saved_cfg['library_manager'] = 'trackseerr'
        cfg.save_config(saved_cfg)
        resp = client.post('/api/library-paths', json={}, headers=headers)
        assert resp.status_code == 200, resp.get_json()
        data = resp.get_json()
        assert data['success']
        assert data['paths'] == [{'lidarr_path': '/music/Artist/Album',
                                 'suggested_local_path': '/music/Artist/Album'}]
        assert cfg.get_config()['trackseerr_user_id'] == 42


def test_resolve_library_manager_falls_back_for_invalid_values(tmp_path, monkeypatch):
    # A persisted value outside the known backends (e.g. a typo) must never be
    # returned verbatim: it falls through to the env fallback and then the
    # default, so the UI selector and routing always see a valid backend id.
    monkeypatch.delenv('BLISSFUL_REQUEST_BACKEND', raising=False)

    # A valid persisted value is returned unchanged.
    ok = tmp_path / 'ok.json'
    ok.write_text(json.dumps({'library_manager': 'trackseerr'}), encoding='utf-8')
    assert ConfigManager(config_file=str(ok)).resolve_library_manager() == 'trackseerr'

    # A garbage persisted value falls through to the default when no env is set.
    garbage = tmp_path / 'garbage.json'
    garbage.write_text(json.dumps({'library_manager': 'foobar'}), encoding='utf-8')
    assert ConfigManager(config_file=str(garbage)).resolve_library_manager() == 'lidarr'

    # With a valid env value set, the garbage falls through to the env.
    monkeypatch.setenv('BLISSFUL_REQUEST_BACKEND', 'trackseerr')
    assert ConfigManager(config_file=str(garbage)).resolve_library_manager() == 'trackseerr'

    # The env value is validated the same way: an invalid env value also lands
    # on the default instead of being returned or misrouted.
    monkeypatch.setenv('BLISSFUL_REQUEST_BACKEND', 'trackseer')
    assert ConfigManager(config_file=str(garbage)).resolve_library_manager() == 'lidarr'


def test_api_config_surfaces_resolved_library_manager(monkeypatch, tmp_path):
    # The UI selector reads /api/config; it must always receive a value that
    # matches a known option, even when the persisted value is invalid (e.g.
    # a typo): the resolved fallback is surfaced instead.
    from flask import Flask
    from extend.routes import register_routes

    monkeypatch.setenv('BLISSFUL_AUTH_TOKEN', 'topsecret-topsecret-topsecret-topsecret')
    monkeypatch.delenv('BLISSFUL_REQUEST_BACKEND', raising=False)
    config_file = tmp_path / 'config.json'
    config_file.write_text(json.dumps({'library_manager': 'trackseer'}), encoding='utf-8')
    cfg = ConfigManager(config_file=str(config_file))
    app = Flask(__name__, template_folder=str(Path(__file__).resolve().parents[1] / 'templates'))
    install_auth(app, cfg)

    class Stub:
        def __init__(self, *a, **k):
            pass

    register_routes(
        app=app, config_manager=cfg, lidarr_client=Stub,
        download_manager=Stub(), audio_converter=Stub(), source_manager=Stub(),
        auth_manager=Stub(), request_manager=Stub(), album_manager=Stub(),
        track_manager=Stub(), sources_api=Stub(), system_utils=Stub(),
        job_manager=None,
    )
    headers = {'X-Blissful-Token': 'topsecret-topsecret-topsecret-topsecret'}
    with app.test_client() as client:
        resp = client.get('/api/config', headers=headers)
        assert resp.status_code == 200
        assert resp.get_json()['library_manager'] == 'lidarr'


def test_library_paths_routes_invalid_value_to_default_backend(monkeypatch, tmp_path):
    # A typo'd persisted value must not misroute library paths to the
    # Trackseerr client: it resolves to the default backend (Lidarr).
    from flask import Flask
    from extend.routes import register_routes

    monkeypatch.setenv('BLISSFUL_AUTH_TOKEN', 'topsecret-topsecret-topsecret-topsecret')
    monkeypatch.delenv('BLISSFUL_REQUEST_BACKEND', raising=False)
    config_file = tmp_path / 'config.json'
    config_file.write_text(json.dumps({
        'library_manager': 'trackseer',
        'lidarr_url': 'http://lidarr:8686',
        'lidarr_api_key': 'key',
    }), encoding='utf-8')
    cfg = ConfigManager(config_file=str(config_file))
    app = Flask(__name__, template_folder=str(Path(__file__).resolve().parents[1] / 'templates'))
    install_auth(app, cfg)

    class Stub:
        def __init__(self, *a, **k):
            pass

    class FakeLidarr:
        def test_connection(self):
            return {'success': True, 'message': 'Connected'}

        def get_root_folders(self):
            return [{'path': '/music/Artist/Album'}]

    created = {}

    def fake_create_lidarr(**kwargs):
        created['lidarr'] = kwargs
        return FakeLidarr()

    def forbidden_trackseerr(**kwargs):
        created['trackseerr_misroute'] = True
        raise AssertionError('invalid persisted value must not route to Trackseerr')

    monkeypatch.setattr('extend.routes.create_lidarr_client', fake_create_lidarr)
    monkeypatch.setattr('extend.routes.create_trackseerr_client', forbidden_trackseerr)
    register_routes(
        app=app, config_manager=cfg, lidarr_client=Stub,
        download_manager=Stub(), audio_converter=Stub(), source_manager=Stub(),
        auth_manager=Stub(), request_manager=Stub(), album_manager=Stub(),
        track_manager=Stub(), sources_api=Stub(), system_utils=Stub(),
        job_manager=None,
    )
    headers = {'X-Blissful-Token': 'topsecret-topsecret-topsecret-topsecret'}
    with app.test_client() as client:
        resp = client.post('/api/library-paths', json={}, headers=headers)
        assert resp.status_code == 200, resp.get_json()
        data = resp.get_json()
        assert data['success']
        assert data['library_manager'] == 'lidarr'
        assert data['paths'] == [{'lidarr_path': '/music/Artist/Album',
                                  'suggested_local_path': '/music/Artist/Album'}]
        assert created['lidarr']['url'] == 'http://lidarr:8686'
        assert 'trackseerr_misroute' not in created


def test_test_trackseerr_blank_password_uses_saved(monkeypatch, tmp_path):
    from flask import Flask
    from extend.routes import register_routes

    monkeypatch.setenv('BLISSFUL_AUTH_TOKEN', 'topsecret-topsecret-topsecret-topsecret')
    cfg = ConfigManager(config_file=str(tmp_path / 'config.json'))
    app = Flask(__name__, template_folder=str(Path(__file__).resolve().parents[1] / 'templates'))
    install_auth(app, cfg)

    class Stub:
        def __init__(self, *a, **k):
            pass

        def check_ffmpeg(self):
            return True

        def check_ytdlp(self):
            return True

        def check_runtime_health(self):
            return {'js_runtime_available': False, 'pot_provider_reachable': False}

    class FakeClient:
        def __init__(self, *a, **k):
            self.kwargs = k

        def login(self):
            return {'success': True,
                    'message': 'Logged in as admin',
                    'user': {'id': 42, 'username': 'admin'}}

        def test_connection(self):
            return {'success': True, 'message': 'Connected'}

    created = {}

    def fake_create(**kwargs):
        client = FakeClient()
        created['client'] = client
        created['kwargs'] = kwargs
        return client

    monkeypatch.setattr('extend.routes.create_trackseerr_client', fake_create)
    register_routes(
        app=app, config_manager=cfg, lidarr_client=Stub,
        download_manager=Stub(), audio_converter=Stub(), source_manager=Stub(),
        auth_manager=Stub(), request_manager=Stub(), album_manager=Stub(),
        track_manager=Stub(), sources_api=Stub(), system_utils=Stub(),
        job_manager=None,
    )
    cfg.save_config({
        'trackseerr_url': 'http://trackseerr:5250',
        'trackseerr_username': 'old-user',
        'trackseerr_password': 'saved-secret',
    })
    token = 'topsecret-topsecret-topsecret-topsecret'
    headers = {'Authorization': 'Bearer ' + token}

    with app.test_client() as client:
        resp = client.post('/api/test-trackseerr', json={
            'trackseerr_url': 'http://trackseerr:5250',
            'trackseerr_username': 'admin',
        }, headers=headers)
        assert resp.status_code == 200, resp.get_json()
        assert resp.get_json()['success']
        assert created['kwargs']['password'] == 'saved-secret'
        saved_cfg = cfg.get_config()
        assert saved_cfg['trackseerr_password'] == 'saved-secret'
        assert saved_cfg['trackseerr_username'] == 'admin'


def test_test_trackseerr_different_url_rejects_saved_password(monkeypatch, tmp_path):
    from flask import Flask
    from extend.routes import register_routes

    monkeypatch.setenv('BLISSFUL_AUTH_TOKEN', 'topsecret-topsecret-topsecret-topsecret')
    cfg = ConfigManager(config_file=str(tmp_path / 'config.json'))
    app = Flask(__name__, template_folder=str(Path(__file__).resolve().parents[1] / 'templates'))
    install_auth(app, cfg)

    class Stub:
        def __init__(self, *a, **k):
            pass

        def check_ffmpeg(self):
            return True

        def check_ytdlp(self):
            return True

        def check_runtime_health(self):
            return {'js_runtime_available': False, 'pot_provider_reachable': False}

    created = {}

    def fake_create(**kwargs):
        created['kwargs'] = kwargs

        class FakeClient:
            def login(self):
                return {'success': True, 'message': 'ok', 'user': {'id': 1}}

            def test_connection(self):
                return {'success': True}
        return FakeClient()

    monkeypatch.setattr('extend.routes.create_trackseerr_client', fake_create)
    register_routes(
        app=app, config_manager=cfg, lidarr_client=Stub,
        download_manager=Stub(), audio_converter=Stub(), source_manager=Stub(),
        auth_manager=Stub(), request_manager=Stub(), album_manager=Stub(),
        track_manager=Stub(), sources_api=Stub(), system_utils=Stub(),
        job_manager=None,
    )
    cfg.save_config({
        'trackseerr_url': 'http://trackseerr:5250',
        'trackseerr_username': 'old-user',
        'trackseerr_password': '***',
    })
    token = 'topsecret-topsecret-topsecret-topsecret'
    headers = {'X-Blissful-Token': token}

    with app.test_client() as client:
        resp = client.post('/api/test-trackseerr', json={
            'trackseerr_url': 'http://attacker.example:9999',
            'trackseerr_username': 'admin',
        }, headers=headers)
        assert resp.status_code == 400, resp.get_json()
        assert not resp.get_json()['success']
        # The saved password must not be sent to a different URL: the client
        # is never created when no password is supplied for that instance.
        assert 'kwargs' not in created


def test_library_paths_trackseerr_paginated(monkeypatch, tmp_path):
    from flask import Flask
    from extend.routes import register_routes

    monkeypatch.setenv('BLISSFUL_AUTH_TOKEN', 'topsecret-topsecret-topsecret-topsecret')
    cfg = ConfigManager(config_file=str(tmp_path / 'config.json'))
    app = Flask(__name__, template_folder=str(Path(__file__).resolve().parents[1] / 'templates'))
    install_auth(app, cfg)

    class Stub:
        def __init__(self, *a, **k):
            pass

        def check_ffmpeg(self):
            return True

        def check_ytdlp(self):
            return True

        def check_runtime_health(self):
            return {'js_runtime_available': False, 'pot_provider_reachable': False}

    class FakeClient:
        def __init__(self, *a, **k):
            pass

        def login(self):
            return {'success': True,
                    'message': 'Logged in as admin',
                    'user': {'id': 42, 'username': 'admin'}}

        def test_connection(self):
            return {'success': True, 'message': 'Connected'}

        def get_root_folders(self):
            raise RuntimeError('404')

        def get_library_albums(self):
            raise AssertionError('paginated path should be used')

        def get_library_albums_paginated(self):
            # First page has no paths; the real root folder only appears later.
            return [{'path': None, 'id': 1}] + [{'path': '/music/Artist/Album', 'id': 2}]

    created = {}

    def fake_create(**kwargs):
        client = FakeClient()
        created['client'] = client
        return client

    monkeypatch.setattr('extend.routes.create_trackseerr_client', fake_create)
    register_routes(
        app=app, config_manager=cfg, lidarr_client=Stub,
        download_manager=Stub(), audio_converter=Stub(), source_manager=Stub(),
        auth_manager=Stub(), request_manager=Stub(), album_manager=Stub(),
        track_manager=Stub(), sources_api=Stub(), system_utils=Stub(),
        job_manager=None,
    )
    cfg.save_config({
        'library_manager': 'trackseerr',
        'trackseerr_url': 'http://trackseerr:5250',
        'trackseerr_username': 'admin',
        'trackseerr_password': 'saved-secret',
        'trackseerr_user_id': 42,
    })
    token = 'topsecret-topsecret-topsecret-topsecret'
    headers = {'Authorization': 'Bearer ' + token}

    with app.test_client() as client:
        resp = client.post('/api/library-paths', json={}, headers=headers)
        assert resp.status_code == 200, resp.get_json()
        data = resp.get_json()
        assert data['success']
        assert {'lidarr_path': '/music/Artist/Album',
                'suggested_local_path': '/music/Artist/Album'} in data['paths']


def test_env_overrides_are_applied(monkeypatch, tmp_path):
    monkeypatch.setenv('BLISSFUL_AUTH_TOKEN', 'env-secret')
    monkeypatch.setenv('POT_PROVIDER_URL', 'http://sidecar:9000')
    monkeypatch.setenv('ENABLE_POT_PROVIDER', 'false')
    cfg = ConfigManager(config_file=str(tmp_path / 'config.json')).get_config()
    assert cfg['auth_token'] == 'env-secret'
    assert cfg['pot_provider_url'] == 'http://sidecar:9000'


def test_ydl_opts_include_deno_and_pot_provider(monkeypatch, tmp_path):
    deno = tmp_path / 'deno'
    deno.write_text('fake', encoding='utf-8')
    monkeypatch.setenv('DENO_PATH', str(deno))
    monkeypatch.setenv('POT_PROVIDER_URL', 'http://blissful-pot:4416')
    monkeypatch.delenv('YT_DLP_JS_RUNTIMES', raising=False)
    monkeypatch.delenv('YT_DLP_EXTRACTOR_ARGS', raising=False)
    monkeypatch.delenv('ENABLE_POT_PROVIDER', raising=False)
    manager = DownloadManager(download_dir=str(tmp_path / 'downloads'))
    opts = manager._build_ydl_opts(str(tmp_path / 'song.%(ext)s'))
    assert opts['extractor_args']['youtubepot-bgutilhttp']['base_url'] == [
        'http://blissful-pot:4416']
    assert opts['js_runtimes']['deno']['path'] == str(deno)


def test_pot_provider_can_be_disabled(monkeypatch, tmp_path):
    monkeypatch.setenv('ENABLE_POT_PROVIDER', 'false')
    monkeypatch.delenv('YT_DLP_JS_RUNTIMES', raising=False)
    manager = DownloadManager(download_dir=str(tmp_path / 'downloads'))
    opts = manager._build_ydl_opts('out.%(ext)s')
    assert 'youtubepot-bgutilhttp' not in opts.get('extractor_args', {})


def test_source_list_has_no_spotify_and_uses_bandcamp_prefix(tmp_path):
    manager = DownloadManager(download_dir=str(tmp_path / 'downloads'))
    priorities = [
        {'name': 'Spotify', 'search': 'spotify.com', 'enabled': True},
        {'name': 'Bandcamp', 'search': 'bandcamp.com', 'enabled': True},
        {'name': 'YouTube Music', 'search': 'music.youtube.com', 'enabled': True},
    ]
    sources = manager._build_source_list('Artist - Title', priorities)
    assert not any('spotify' in s.lower() for s in sources)
    assert any(s.startswith('bandcamp:') for s in sources)
    assert any('ytsearch' in s for s in sources)


def test_duration_validation():
    assert DownloadManager.is_duration_acceptable(300, 300.12)
    assert not DownloadManager.is_duration_acceptable(371, 300.12)


def test_add_metadata_builds_ffmpeg_command(monkeypatch, tmp_path):
    converter = AudioConverter()
    captured = {}

    class FakeResult:
        returncode = 0
        stderr = ''

    def fake_run(cmd, **kwargs):
        captured['cmd'] = cmd
        Path(cmd[-1]).write_bytes(b'tagged')
        return FakeResult()

    monkeypatch.setattr('subprocess.run', fake_run)
    audio = tmp_path / 'song.mp3'
    audio.write_bytes(b'id3')
    ok = converter.add_metadata(
        str(audio), artist='Artist', title='Title', album='Album',
        year='2026', track_number='3', album_artist='Album Artist',
        disc='2', genre='Rock',
    )
    assert ok is True
    cmd = captured['cmd']
    for tag in ('artist=Artist', 'title=Title', 'album=Album', 'date=2026',
                'track=3', 'album_artist=Album Artist', 'disc=2', 'genre=Rock'):
        assert f'-metadata' in cmd and tag in cmd


def test_naming_render_handles_multidisc():
    name = render_track_filename(
        '{track:00} - {title}',
        {'track': 3, 'title': 'Song', 'disc': 2, 'artist': 'A', 'album': 'B'},
    )
    assert name == '02 03 - Song'  # multi-disc tracks get a disc prefix
    tagged = render_track_filename(
        '{disc:00}-{track:00} - {title}',
        {'track': 3, 'title': 'Song', 'disc': 2},
    )
    assert tagged == '02-03 - Song'


def test_empty_album_tracks_is_success():
    class Config:
        def get_config(self):
            return {'lidarr_url': 'http://lidarr:8686', 'lidarr_api_key': 'key'}

    class Client:
        def __init__(self, **kwargs):
            pass

        def get_album_tracks(self, album_id):
            return []

    result = AlbumManager(Config(), Client, None, None).get_album_tracks(1)
    assert result['success'] is True
    assert result['tracks'] == []
    assert result['total'] == 0


def test_bandcamp_resolver_never_returns_search_page(monkeypatch):
    class FakeResponse:
        status_code = 200
        text = ('<a class="search-item" href="https://artist.bandcamp.com/track/real-song">'
                'Real Song</a>')

    monkeypatch.setattr('requests.get', lambda *a, **k: FakeResponse())
    url = BandcampResolver().resolve('artist real song')
    assert url and '/track/' in url
    assert 'search?q=' not in url


def test_auth_gates_api_but_not_health(monkeypatch, tmp_path):
    from flask import Flask, jsonify
    from extend.routes import register_routes

    monkeypatch.setenv('BLISSFUL_AUTH_TOKEN', 'topsecret-topsecret-topsecret-topsecret')
    cfg = ConfigManager(config_file=str(tmp_path / 'config.json'))
    app = Flask(__name__, template_folder=str(Path(__file__).resolve().parents[1] / 'templates'))
    install_auth(app, cfg)

    class Stub:
        def __init__(self, *a, **k):
            pass

        def check_ffmpeg(self):
            return True

        def check_ytdlp(self):
            return True

        def check_runtime_health(self):
            return {'js_runtime_available': False, 'pot_provider_reachable': False}

    register_routes(
        app=app, config_manager=cfg, lidarr_client=Stub,
        download_manager=Stub(), audio_converter=Stub(), source_manager=Stub(),
        auth_manager=Stub(), request_manager=Stub(), album_manager=Stub(),
        track_manager=Stub(), sources_api=Stub(), system_utils=Stub(),
        job_manager=None,
    )
    with app.test_client() as client:
        cross_site = {'Origin': 'https://evil.example'}
        assert client.get('/api/health').status_code == 200
        assert client.get('/api/config', headers=cross_site).status_code == 401
        token = 'topsecret-topsecret-topsecret-topsecret'
        ok = dict(cross_site, Authorization='Bearer ' + token)
        assert client.get('/api/config', headers=ok).status_code == 200
        assert client.post('/api/config', json={}, headers=cross_site).status_code == 401
        # Origin does not matter: same-origin API requests need the token too.
        assert client.get('/api/config', headers={'Origin': 'http://localhost'}).status_code == 401
        token_only = {'X-Blissful-Token': token}
        assert client.get('/api/config', headers=token_only).status_code == 200
        # The token is never rendered into the page; the UI uses a session cookie.
        page = client.get('/')
        assert page.status_code == 200
        assert token.encode() not in page.data
        assert client.post('/api/login', json={'token': 'wrong'}).status_code == 401
        login = client.post('/api/login', json={'token': token})
        assert login.status_code == 200
        assert client.get('/api/config').status_code == 200
        assert client.get('/api/auth/status').get_json()['authenticated'] is True
        assert client.post('/api/logout').status_code == 200
        assert client.get('/api/config').status_code == 401


def test_job_queue_dedupe_and_retry(tmp_path):
    class Config:
        def get_setting(self, key, default=None):
            return 7 if key == 'job_retention_days' else default

    class Albums:
        def download_album(self, **kwargs):
            return {'success': True, 'successful': 1, 'failed': 0, 'total_tracks': 1}

    manager = JobManager(Config(), Albums(), str(tmp_path / 'jobs.json'))
    job, dup = manager.enqueue('album', {'artist': 'A', 'album': 'B', 'tracks': []})
    again, dup2 = manager.enqueue('album', {'artist': 'A', 'album': 'B', 'tracks': []})
    assert dup is False and dup2 is True
    assert again['id'] == job['id']
    assert manager.get_job(job['id'])['status'] == 'pending'
    assert len(manager.list_jobs()) == 1


def test_job_queue_dedupe_ignores_previous_process(tmp_path):
    class Config:
        def get_setting(self, key, default=None):
            return default

    class Albums:
        def download_album(self, **kwargs):
            return {'success': True}

    path = str(tmp_path / 'jobs.json')
    manager = JobManager(Config(), Albums(), path)
    old, _ = manager.enqueue('album', {'artist': 'A', 'album': 'B', 'tracks': []})

    # Simulate a job persisted by a previous process: no current instance id.
    manager.jobs[0].pop('_instance_id')
    manager._persist()
    fresh = JobManager(Config(), Albums(), path)
    new, dup = fresh.enqueue('album', {'artist': 'A', 'album': 'B', 'tracks': []})
    assert dup is False
    assert new['id'] != old['id']
    assert len(fresh.list_jobs()) == 2


def test_job_queue_cancel_pending_and_running(tmp_path):
    class Config:
        def get_setting(self, key, default=None):
            return default

    class Albums:
        def download_album(self, **kwargs):
            return {'success': True, 'successful': 1, 'failed': 0, 'total_tracks': 1}

    manager = JobManager(Config(), Albums(), str(tmp_path / 'jobs.json'))
    pending, _ = manager.enqueue('album', {'artist': 'A', 'album': 'B', 'tracks': []})
    assert manager.cancel_job(pending['id']) is True
    assert manager.get_job(pending['id'])['status'] == 'cancelled'

    # Cannot cancel an already-terminal job.
    assert manager.cancel_job(pending['id']) is False
    assert manager.delete_job(pending['id']) is True
    assert manager.get_job(pending['id']) is None

    # clear_finished removes cancelled jobs.
    running, _ = manager.enqueue('album', {'artist': 'C', 'album': 'D', 'tracks': []})
    manager.jobs[0]['status'] = 'running'
    manager._persist()
    assert manager.cancel_job(running['id']) is True
    removed = manager.clear_finished()
    assert removed >= 1
    assert [j['status'] for j in manager.list_jobs()] == []

def test_job_has_timing_fields_and_child_count(tmp_path):
    class Config:
        def get_setting(self, key, default=None):
            return default

    manager = JobManager(Config(), None, str(tmp_path / 'jobs.json'))
    cleanup, _ = manager.enqueue('cleanup', {'kind': 'cleanup'})
    assert cleanup.get('started_at') is None
    assert cleanup.get('finished_at') is None

    manager.enqueue('album', {'artist': 'A', 'album': 'B', 'tracks': []}, parent_id=cleanup['id'])
    manager.enqueue('album', {'artist': 'C', 'album': 'D', 'tracks': []}, parent_id=cleanup['id'])

    parent = next(j for j in manager.list_jobs() if j['id'] == cleanup['id'])
    assert parent['child_count'] == 2, parent

    # Started/picked up sets started_at.
    picked = manager._next_pending()
    assert picked is not None
    assert picked['started_at'] is not None

    # Terminal status sets finished_at.
    manager.update_job(picked['id'], status='succeeded', result={'successful': 1, 'failed': 0})
    assert manager.get_job(picked['id'])['finished_at'] is not None


def test_userscript_injects_token_and_server_url(tmp_path):
    from extend.system_utils import SystemUtils

    cfg_file = tmp_path / 'config.json'
    cfg_file.write_text(json.dumps({'auth_token': 'script-token'}), encoding='utf-8')
    cfg = ConfigManager(config_file=str(cfg_file))
    script, error = SystemUtils(cfg).generate_userscript('http://blissful.local:7373')
    assert error is None
    assert 'authToken: "script-token"' in script
    assert 'DEFAULT_MICROSERVICE_URL = "http://blissful.local:7373"' in script
    assert 'microserviceUrl: DEFAULT_MICROSERVICE_URL' in script
    assert '${CONFIG.authToken}' in script


def test_source_manager_never_advertises_spotify():
    from extend.source_manager import SourceManager

    manager = SourceManager()
    sources = manager.get_all_extractors()
    assert sources, "expected yt-dlp extractors to load"
    assert not any('spotify' in (s['name'] + s['ie_key']).lower() for s in sources)
    assert manager.search_extractors('spotify') == []


def test_saved_spotify_priority_is_dropped(tmp_path):
    cfg_file = tmp_path / 'config.json'
    cfg_file.write_text(json.dumps({
        'source_priorities': [
            {'name': 'YouTube', 'search': 'youtube.com', 'enabled': True},
            {'name': 'Spotify', 'search': 'spotify.com', 'enabled': True},
        ]
    }), encoding='utf-8')
    cfg = ConfigManager(config_file=str(cfg_file))
    merged = cfg.get_config()
    assert cfg.save_config(merged)
    assert all('spotify' not in str(p).lower() for p in cfg.get_config()['source_priorities'])


def test_security_card_lives_inside_tools_tab():
    from pathlib import Path

    template = (Path(__file__).resolve().parents[1] / 'templates' / 'tabs' /
                'tools_tab.html').read_text(encoding='utf-8-sig').replace('\r\n', '\n')
    tab_start = template.index('<div id="tools-tab"')
    style_start = template.index('\n<style>')
    assert tab_start < template.index('API Security') < style_start


def test_naming_preserves_vinyl_positions_and_drops_empty_year():
    from extend.naming import render_track_filename

    name = render_track_filename(
        '{Artist Name}/{Album Title} ({Release Year})/{track:00} - {Track Title}',
        {'artist': 'A', 'album': 'B', 'year': '', 'track': 'A1', 'title': 'Song'},
    )
    assert 'A1 - Song' in name
    assert '()' not in name


def test_naming_supports_lidarr_medium_tokens():
    from extend.naming import render_track_filename

    name = render_track_filename(
        '{medium:00}-{track:00} - {Track Title} [{Medium Format}]',
        {'disc': 2, 'track': 3, 'title': 'Song', 'mediumFormat': 'LP'},
    )
    assert name == '02-03 - Song [LP]'


def test_lidarr_queue_is_paginated(monkeypatch):
    from extend.lidarr_client import LidarrClient

    calls = []

    class FakeResponse:
        status_code = 200

        def json(self):
            page = calls[-1]['params']['page']
            size = calls[-1]['params']['pageSize']
            count = 250
            start = (page - 1) * size
            return {'totalRecords': count, 'records': [{'id': i} for i in range(start, min(start + size, count))]}

    def fake_get(url, **kwargs):
        calls.append(kwargs)
        return FakeResponse()

    monkeypatch.setattr('requests.get', fake_get)
    client = LidarrClient('http://lidarr:8686', 'key')
    records = client.get_all_queue_records(page_size=200)
    assert len(records) == 250
    assert [c['params']['page'] for c in calls] == [1, 2]


def test_lidarr_post_and_poll_command(monkeypatch):
    from extend.lidarr_client import LidarrClient

    posted = {}

    class FakeResponse:
        status_code = 201

        def json(self):
            return {'id': 77, 'status': 'queued'}

    def fake_post(url, **kwargs):
        posted['json'] = kwargs['json']
        return FakeResponse()

    def fake_get(url, **kwargs):
        class Poll:
            status_code = 200

            def json(self):
                return {'id': 77, 'status': 'completed'}
        return Poll()

    monkeypatch.setattr('requests.post', fake_post)
    monkeypatch.setattr('requests.get', fake_get)
    client = LidarrClient('http://lidarr:8686', 'key')
    assert client.post_command('ManualImport', files=[], importMode=2)['id'] == 77
    assert posted['json']['name'] == 'ManualImport'
    assert client.get_command(77)['status'] == 'completed'


def test_album_places_files_at_exact_target(tmp_path, monkeypatch):
    from extend.album_manager import AlbumManager

    class Config:
        def get_config(self):
            return {'output_format': 'mp3', 'quality': '320k', 'lidarr_path_mapping': {}}

    class Client:
        def __init__(self, **kwargs):
            pass

    class Downloads:
        def __init__(self):
            self.moves = []

        def download_track(self, **kwargs):
            return {'success': True, 'file_path': str(tmp_path / 'src.mp3')}

        def _sanitize_filename(self, name):
            return name

        def move_to_target(self, source_file, target_path, path_mapping=None):
            self.moves.append(target_path)
            return target_path

    class Converter:
        def convert(self, **kwargs):
            return kwargs['input_file']

        def add_metadata(self, *a, **k):
            return True

    downloads = Downloads()
    result = AlbumManager(Config(), Client, downloads, Converter()).download_album(
        'Artist', 'Album',
        [{'title': 'Song', 'target_path': '/media/Music/Artist/Album/01 - Song.mp3'}],
    )
    assert result['success'] is True
    assert downloads.moves == ['/media/Music/Artist/Album/01 - Song.mp3']


def _failed_imports_fixtures():
    queue = [
        {'albumId': 10, 'downloadId': 'd1', 'title': 'healthy candidate',
         'errorMessage': 'The download is stalled with no connections'},
        {'albumId': 10, 'downloadId': 'd1', 'title': 'duplicate',
         'errorMessage': 'The download is stalled with no connections'},
        {'albumId': 11, 'downloadId': 'd2', 'title': 'compilation',
         'errorMessage': 'Sequence contains no matching element'},
    ]
    album = {
        'id': 10, 'title': 'Aeolian', 'monitored': True, 'releaseYear': 2026,
        'artist': {'id': 5, 'artistName': 'The Ocean',
                   'path': '/media/Music/The Ocean'},
        'releases': [{'id': 99, 'monitored': True, 'trackCount': 1}],
    }
    tracks = [{'id': 101, 'title': 'Swoon', 'trackNumber': '8',
               'duration': 300120, 'hasFile': False, 'mediumNumber': 1}]
    return queue, album, tracks


def test_failed_imports_dry_run_filters_and_renders_targets(tmp_path, monkeypatch):
    from extend.failed_imports import FailedImportsRetry

    queue, album, tracks = _failed_imports_fixtures()

    class Client:
        def get_all_queue_records(self, page_size=200):
            return queue

        def get_naming_config(self):
            return {'standardTrackFormat':
                    '{Artist Name}/{Album Title} ({Release Year})/{track:00} - {Track Title}'}

        def get_album(self, aid):
            return album

        def get_album_tracks(self, aid):
            return tracks

        def post_command(self, *a, **k):
            raise AssertionError('dry run must not import')

    class Config:
        def get_config(self):
            return {'output_format': 'mp3', 'lidarr_path_mapping': {}}

    class Jobs:
        def enqueue(self, *a, **k):
            raise AssertionError('dry run must not enqueue')

    retry = FailedImportsRetry(Config(), Client(), None, None, Jobs(),
                               state_path=str(tmp_path / 'state.json'))
    report = retry.run()
    assert report['queue_total'] == 3
    assert report['failures'] == 2  # duplicate removed
    assert len(report['unsupported']) == 1
    assert report['albums'][0]['status'] == 'dry-run'
    assert report['albums'][0]['sent'] == 1
    # target path rendered from Lidarr naming template, not torrent title
    assert not hasattr(retry, '_last_payload')


def test_failed_imports_apply_verifies_and_records_state(tmp_path, monkeypatch):
    from extend.failed_imports import FailedImportsRetry

    queue, album, tracks = _failed_imports_fixtures()
    calls = {}

    class Client:
        def get_all_queue_records(self, page_size=200):
            return queue

        def get_naming_config(self):
            return {'standardTrackFormat': '{track:00} - {Track Title}'}

        def get_album(self, aid):
            return album

        def get_album_tracks(self, aid):
            return tracks

        def post_command(self, name, **body):
            calls['command'] = (name, body)
            return {'id': 77}

        def get_command(self, cid):
            return {'status': 'completed'}

    class Config:
        def get_config(self):
            return {'output_format': 'mp3', 'lidarr_path_mapping': {}}

    class Jobs:
        def __init__(self):
            self.payload = None

        def enqueue(self, kind, payload, **kwargs):
            self.payload = payload
            return {'id': 'job-1'}, False

        def get_job(self, jid):
            return {'id': jid, 'status': 'succeeded',
                    'result': {'successful': 1, 'failed': 0}}

    jobs = Jobs()
    retry = FailedImportsRetry(Config(), Client(), None, None, jobs,
                               state_path=str(tmp_path / 'state.json'))
    monkeypatch.setattr('os.path.exists', lambda p: True)
    monkeypatch.setattr(retry, '_ffprobe', lambda p: {
        'format': {'duration': '300.12', 'tags': {
            'title': 'Swoon', 'artist': 'The Ocean',
            'album_artist': 'The Ocean', 'album': 'Aeolian',
            'track': '8/11', 'disc': '1/1', 'date': '2026'}}})

    report = retry.run(apply=True)
    assert report['albums'][0]['status'] == 'succeeded'
    assert jobs.payload['tracks'][0]['duration'] == 300120
    name, body = calls['command']
    assert name == 'ManualImport'
    assert body['files'][0]['trackIds'] == [101]
    assert body['files'][0]['albumReleaseId'] == 99
    assert body['importMode'] == 2
    state = json.loads((tmp_path / 'state.json').read_text(encoding='utf-8'))
    assert '10' in state

    # A second run must not re-send the album.
    report2 = retry.run(apply=True)
    assert report2['albums'][0]['status'] == 'skipped'
    assert 'already recorded' in report2['albums'][0]['reason']


def test_failed_imports_rejects_bad_duration(tmp_path):
    from extend.failed_imports import FailedImportsRetry

    assert FailedImportsRetry._duration_ok(300.12, 300120)
    assert not FailedImportsRetry._duration_ok(7929, 452000)
    assert not FailedImportsRetry._duration_ok(None, 300120)
    tags = {'title': 'T', 'artist': 'A', 'album_artist': 'A',
            'album': 'B', 'track': '1', 'disc': '1', 'date': '2026'}
    assert FailedImportsRetry._tags_ok(tags)
    assert not FailedImportsRetry._tags_ok({k: v for k, v in tags.items()
                                            if k != 'date'})
    assert FailedImportsRetry._tags_ok(
        {k: v for k, v in tags.items() if k != 'date'}, require_date=False)


def test_failed_imports_reset_clears_state(tmp_path):
    from extend.failed_imports import FailedImportsRetry

    state = tmp_path / 'state.json'
    state.write_text('{"10": {}}', encoding='utf-8')
    retry = FailedImportsRetry(None, None, None, None, None, state_path=str(state))
    report = retry.run(reset=True)
    assert report['reset'] is True
    assert not state.exists()


def test_config_has_wanted_search_defaults(tmp_path):
    cfg = ConfigManager(config_file=str(tmp_path / 'config.json')).get_config()
    assert cfg['wanted_search_enabled'] is False
    assert cfg['stale_cleanup_enabled'] is False
    assert cfg['stale_cleanup_interval_hours'] == 6
    assert cfg['stale_cleanup_wait_minutes'] == 10
    assert cfg['prefer_blissful_for_stale'] is True
    assert cfg['gapfill_job_timeout_minutes'] == 15
    assert cfg['stale_cleanup_remove_from_client'] is True
    assert cfg['wanted_search_timeout_minutes'] == 10
    assert cfg['lidarr_command_timeout_minutes'] == 30
    assert cfg['prefer_blissful_for_wanted'] is True


def test_lidarr_wanted_and_queue_delete(monkeypatch):
    from extend.lidarr_client import LidarrClient

    calls = []

    class FakeResponse:
        status_code = 200

        def json(self):
            return {'totalRecords': 0, 'records': []}

    class FakeDelete:
        status_code = 204

    def fake_get(url, **kwargs):
        calls.append(('get', kwargs.get('params')))
        return FakeResponse()

    def fake_delete(url, **kwargs):
        calls.append(('delete', url, kwargs.get('params')))
        return FakeDelete()

    monkeypatch.setattr('requests.get', fake_get)
    monkeypatch.setattr('requests.delete', fake_delete)
    client = LidarrClient('http://lidarr:8686', 'key')
    client.get_wanted_missing(page=2, page_size=50)
    result = client.delete_queue_item(123)
    assert result['success'] is True
    assert calls[0] == ('get', {'page': 2, 'pageSize': 50,
                                'sortKey': 'releaseDate',
                                'sortDirection': 'descending'})
    assert calls[1][0] == 'delete'
    assert calls[1][1].endswith('/api/v1/queue/123')
    assert calls[1][2] == {'removeFromClient': True, 'blocklist': False,
                           'skipRedownload': True, 'changeCategory': False}


def _wanted_service(tmp_path, enabled=True, client=None, gapfill=None,
                    prefer_gapfill=True):
    from extend.wanted_search import WantedSearchService

    class Config:
        def get_config(self):
            return {
                'wanted_search_enabled': enabled,
                'stale_cleanup_enabled': False,
                'stale_cleanup_interval_hours': 6,
                'stale_cleanup_wait_minutes': 10,
                'prefer_blissful_for_stale': prefer_gapfill,
                'wanted_search_timeout_minutes': 10,
                'prefer_blissful_for_wanted': True,
                'stale_cleanup_remove_from_client': True,
            }

    svc = WantedSearchService(Config(), client or object(),
                              str(tmp_path / 'wanted-state.json'),
                              gapfill=gapfill)
    if client is not None:
        svc._client = client
    return svc


def test_wanted_search_dry_run_and_gate(tmp_path):
    class Client:
        def get_wanted_missing(self, page=1, page_size=200):
            return {'totalRecords': 2, 'records': [
                {'id': 1, 'title': 'One', 'artist': {'artistName': 'A'}},
                {'id': 2, 'title': 'Two', 'artist': {'artistName': 'B'}},
            ]}

    svc = _wanted_service(tmp_path, enabled=True, client=Client())
    report = svc.search(album_ids=[1, 2], apply=False)
    assert report['success'] is True
    assert report['applied'] is False
    assert report['count'] == 2
    assert 'dry run' in report['note']

    disabled = _wanted_service(tmp_path, enabled=False)
    blocked = disabled.search(apply=True)
    assert blocked['success'] is False
    assert 'disabled' in blocked['error']


def test_wanted_search_apply_posts_commands(tmp_path):
    calls = []

    class Client:
        def get_wanted_missing(self, page=1, page_size=200):
            return {'totalRecords': 1, 'records': [{
                'id': 3, 'title': 'Still Missing',
                'artist': {'artistName': 'Artist'}, 'albumType': 'Album',
                'releaseDate': '2026-01-01T00:00:00Z', 'monitored': True,
            }]}

        def get_album_tracks(self, aid):
            return [{'id': 1, 'hasFile': False}]

        def post_command(self, name, **body):
            calls.append((name, body))
            return {'id': 42}

        def get_command(self, cid):
            return {'id': cid, 'status': 'completed', 'message': '0 reports downloaded'}

    class Gapfill:
        def gapfill_album(self, aid, apply=True, source='', progress=None, **kwargs):
            calls.append(('gapfill', aid, source))
            return {'status': 'succeeded', 'imported': 1}

    svc = _wanted_service(tmp_path, client=Client(), gapfill=Gapfill())
    selected = svc.search(album_ids=['3', 'bad'], apply=True)
    assert selected['command_id'] == 42
    assert selected['command_status'] == 'completed'
    assert calls[0] == ('AlbumSearch', {'albumIds': [3]})
    assert ('gapfill', 3, 'wanted-search-fallback') in calls
    assert selected['fallback'][0]['status'] == 'succeeded'

    all_report = svc.search(apply=True)
    assert all_report['mode'] == 'all'
    assert ('MissingAlbumSearch', {}) in calls


def test_stale_cleanup_deletes_only_after_import(tmp_path, monkeypatch):
    import extend.wanted_search as wanted_mod

    monkeypatch.setattr(wanted_mod.time, 'sleep', lambda *a, **k: None)

    calls = []
    track_calls = {'n': 0}

    class Client:
        def get_all_queue_records(self, page_size=200):
            return [
                {'id': 11, 'albumId': 10, 'downloadId': 'd1',
                 'title': 'Stalled album',
                 'errorMessage': 'The download is stalled with no connections'},
                {'id': 12, 'albumId': 20, 'downloadId': 'd2',
                 'title': 'Healthy', 'errorMessage': ''},
            ]

        def get_album_tracks(self, aid):
            track_calls['n'] += 1
            return [{'id': 1, 'hasFile': False}]

        def post_command(self, name, **body):
            calls.append(('search', name, body))
            return {'id': 77}

        def get_command(self, cid):
            return {'id': cid, 'status': 'completed'}

        def delete_queue_item(self, rid, **kwargs):
            calls.append(('delete', rid, kwargs))
            return {'success': True}

    class Gapfill:
        def gapfill_album(self, aid, apply=True, source='', progress=None, **kwargs):
            calls.append(('gapfill', aid, apply, source))
            return {'status': 'succeeded', 'imported': 1}

    svc = _wanted_service(tmp_path, client=Client(), gapfill=Gapfill())
    stale = svc.get_stale()
    assert [record['id'] for record in stale] == [11]

    dry = svc.cleanup_stale(apply=False)
    assert dry['counts']['deleted'] == 0
    assert not any(c[0] == 'delete' for c in calls)

    applied = svc.cleanup_stale(apply=True, wait_minutes=1)
    assert applied['counts']['imported'] == 1
    assert applied['counts']['deleted'] == 1
    assert calls[0] == ('gapfill', 10, True, 'stale-cleanup')
    assert not any(c[0] == 'search' for c in calls)
    assert calls[-1][0] == 'delete' and calls[-1][1] == 11

    # No state memo: the same album is eligible again if Lidarr still lists it.
    again = svc.cleanup_stale(apply=True, wait_minutes=1)
    assert again['counts']['deleted'] == 1
    assert calls.count(('gapfill', 10, True, 'stale-cleanup')) == 2


def test_get_stale_resolves_album_metadata_from_lidarr(tmp_path):
    """Queue rows carry only albumId; stale list must show artist/album.

    The raw torrent title (often a hash) is kept separately.
    """
    class Client:
        def get_all_queue_records(self, page_size=200):
            return [{'id': 11, 'albumId': 18768, 'downloadId': 'd1',
                     'title': '4c492c3fb526923bd80a487a4cf6e1098d951bbf',
                     'errorMessage': 'qBittorrent is downloading metadata'}]

        def get_album(self, aid):
            return {'title': 'The Best Of Blue Öyster Cult',
                    'artist': {'artistName': 'Blue Öyster Cult'}}

    svc = _wanted_service(tmp_path, client=Client())
    stale = svc.get_stale()
    assert len(stale) == 1
    assert stale[0]['artist'] == 'Blue Öyster Cult'
    assert stale[0]['albumTitle'] == 'The Best Of Blue Öyster Cult'
    assert stale[0]['title'] == 'The Best Of Blue Öyster Cult'
    assert stale[0]['downloadTitle'].startswith('4c492c3f')


def test_get_stale_only_uses_activity_queue_records(tmp_path):
    """Stale detection must ignore anything that is not a live queue download.

    Every candidate comes from GET /api/v1/queue and must carry Lidarr's
    queue id and downloadId; history-style records are excluded.
    """
    class Client:
        def get_all_queue_records(self, page_size=200):
            return [
                # genuine activity-queue download (unhealthy)
                {'id': 11, 'albumId': 10, 'downloadId': 'd1',
                 'title': 'Stalled',
                 'errorMessage': 'The download is stalled with no connections'},
                # history-style record: no queue id / downloadId -> ignored
                {'albumId': 99, 'title': 'Old history item',
                 'errorMessage': 'The download is stalled with no connections'},
                # another queue item missing downloadId -> ignored
                {'id': 12, 'albumId': 88,
                 'errorMessage': 'The download is stalled with no connections'},
                # healthy queue item -> not unhealthy
                {'id': 13, 'albumId': 77, 'downloadId': 'd3',
                 'title': 'Healthy', 'errorMessage': ''},
            ]

    svc = _wanted_service(tmp_path, client=Client())
    stale = svc.get_stale()
    assert [record['id'] for record in stale] == [11]
    assert all(record.get('downloadId') for record in stale)

def test_cli_json_only_emits_pure_json():
    import os
    import subprocess
    import sys

    env = os.environ.copy()
    env['WANTED_SEARCH_ENABLED'] = 'true'
    result = subprocess.run(
        [sys.executable, 'Blissful.py', '--wanted-search', '--json-only'],
        cwd=str(APP_DIR), env=env, stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT, text=True, timeout=30
    )
    payload = json.loads(result.stdout)
    assert payload['success'] is True
    assert payload['applied'] is False


def test_wanted_service_tracks_active_run(tmp_path):
    svc = _wanted_service(tmp_path)
    assert svc.get_active() is None
    svc._set_active(kind='cleanup', phase='searching', scanned=2)
    active = svc.get_active()
    assert active['kind'] == 'cleanup'
    assert active['phase'] == 'searching'
    svc._finish_active('completed', kind='cleanup')
    assert svc.get_active() is None
    assert svc.get_last_activity()['status'] == 'completed'


def test_wanted_status_route_exposes_progress():
    from flask import Flask
    from extend.routes import register_routes

    class Stub:
        def __init__(self, *a, **k):
            pass

    class Config:
        def get_config(self):
            return {'wanted_search_enabled': True, 'stale_cleanup_enabled': False,
                    'stale_cleanup_interval_hours': 6,
                    'stale_cleanup_wait_minutes': 10}

    class Wanted:
        def get_active(self):
            return {'kind': 'cleanup', 'phase': 'waiting for import', 'searched': 1}

        def get_last_activity(self):
            return None

    app = Flask(__name__)
    register_routes(app=app, config_manager=Config(), lidarr_client=Stub,
                    download_manager=Stub(), audio_converter=Stub(),
                    source_manager=Stub(), auth_manager=Stub(),
                    request_manager=Stub(), album_manager=Stub(),
                    track_manager=Stub(), sources_api=Stub(), system_utils=Stub(),
                    job_manager=None, wanted_search=Wanted())
    with app.test_client() as client:
        data = client.get('/api/wanted/status').get_json()
    assert data['active']['phase'] == 'waiting for import'


def test_search_downloads_only_selected_candidate(tmp_path, monkeypatch):
    import extend.download_manager as dm

    calls = []

    class FakeYDL:
        def __init__(self, opts):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def extract_info(self, url, download=False):
            calls.append(('extract', download))
            return {'entries': [
                {'id': 'first', 'title': 'A'},
                {'id': 'second', 'title': 'B'},
            ]}

        def process_ie_result(self, info, download=True):
            calls.append(('process', info['id'], download))
            return info

    monkeypatch.setattr(dm.yt_dlp, 'YoutubeDL', FakeYDL)
    manager = dm.DownloadManager(str(tmp_path))
    manager.temp_dir.mkdir(parents=True, exist_ok=True)
    (manager.temp_dir / 'Artist - Title.mp3').write_bytes(b'x')
    manager._download_from_source('ytsearch2:Artist - Title', 'Artist', 'Title')
    assert calls == [('extract', False), ('process', 'first', True)]


def test_progress_logger_reports_search_candidate_position():
    from extend.download_manager import _ProgressLogger

    seen = []
    sink = lambda **details: seen.append(details)
    log = _ProgressLogger(sink, base=logging.getLogger('test-progress'))
    log.info('[download] Downloading item 3 of 10')
    log.debug('[download] Downloading item 7 of 10')
    log.info('nothing interesting')
    assert seen == [
        {'candidate_index': 3, 'candidate_total': 10},
        {'candidate_index': 7, 'candidate_total': 10},
    ]


def test_wanted_status_merges_live_candidate_progress():
    from flask import Flask
    from extend.routes import register_routes

    class Stub:
        def __init__(self, *a, **k):
            pass

    class Config:
        def get_config(self):
            return {'wanted_search_enabled': True, 'stale_cleanup_enabled': False,
                    'stale_cleanup_interval_hours': 6,
                    'stale_cleanup_wait_minutes': 10}

    class Wanted:
        def get_active(self):
            return {'kind': 'cleanup', 'phase': 'download job running'}

        def get_last_activity(self):
            return None

    class Download:
        def get_download_progress(self):
            return {'candidate_index': 4, 'candidate_total': 10,
                    'status': 'trying', 'source': 'ytsearch10:x',
                    'attempts': [], 'pending': 6}

    app = Flask(__name__)
    register_routes(app=app, config_manager=Config(), lidarr_client=Stub,
                    download_manager=Download(), audio_converter=Stub(),
                    source_manager=Stub(), auth_manager=Stub(),
                    request_manager=Stub(), album_manager=Stub(),
                    track_manager=Stub(), sources_api=Stub(), system_utils=Stub(),
                    job_manager=None, wanted_search=Wanted())
    with app.test_client() as client:
        data = client.get('/api/wanted/status').get_json()
    assert data['active']['download_candidate_current'] == 4
    assert data['active']['download_candidate_total'] == 10
    assert data['active']['download_status'] == 'trying'


def test_cleanup_skips_album_already_imported_by_job_history(tmp_path):
    class Config:
        def get_setting(self, key, default=None):
            return default

    manager = JobManager(Config(), None, str(tmp_path / 'jobs.json'))
    job, _ = manager.enqueue('album', {'album_id': 10, 'artist': 'A', 'album': 'B'})
    manager.jobs[0]['status'] = 'succeeded'
    manager.jobs[0]['finished_at'] = datetime.now(timezone.utc).isoformat()
    manager._persist()

    calls = []
    deleted = []

    class Client:
        def get_all_queue_records(self, page_size=200):
            return [{'id': 11, 'albumId': 10, 'downloadId': 'd1', 'title': 'B',
                     'errorMessage': 'The download is stalled with no connections'}]

        def get_album_tracks(self, aid):
            return [{'title': 't1', 'hasFile': False}]

        def delete_queue_item(self, rid, **kwargs):
            deleted.append(rid)
            return {'success': True}

    class Gapfill:
        def gapfill_album(self, aid, apply=True, source='', progress=None, **kwargs):
            calls.append(aid)
            return {'status': 'succeeded', 'imported': 1}

    svc = _wanted_service(tmp_path, client=Client(), gapfill=Gapfill())
    svc.job_manager = manager
    report = svc.cleanup_stale(apply=True, wait_minutes=1)
    assert calls == []
    assert deleted == [11]
    assert report['counts']['deleted'] == 1
    assert any('already imported successfully' in str(s) for s in report['skipped'])


def test_cleanup_deletes_queue_when_lidarr_has_all_tracks(tmp_path):
    deleted = []
    calls = []

    class Client:
        def get_all_queue_records(self, page_size=200):
            return [{'id': 11, 'albumId': 10, 'downloadId': 'd1', 'title': 'B',
                     'errorMessage': 'qBittorrent is downloading metadata'}]

        def get_album_tracks(self, aid):
            return [{'title': 't1', 'hasFile': True}]

        def delete_queue_item(self, rid, **kwargs):
            deleted.append(rid)
            return {'success': True}

    class Gapfill:
        def gapfill_album(self, aid, apply=True, source='', progress=None, **kwargs):
            calls.append(aid)
            return {'status': 'succeeded', 'imported': 1}

    svc = _wanted_service(tmp_path, client=Client(), gapfill=Gapfill())
    report = svc.cleanup_stale(apply=True, wait_minutes=1)
    assert calls == []
    assert deleted == [11]
    assert report['counts']['deleted'] == 1
    assert any('already imported in Lidarr' in str(s) for s in report['skipped'])


def test_retry_job_keeps_original_track_total(tmp_path):
    class Config:
        def get_setting(self, key, default=None):
            return default

    class Album:
        def __init__(self):
            self.captured = {}
        def download_album(self, **kwargs):
            self.captured = kwargs
            total = int(kwargs.get('total_tracks') or 0)
            return {
                'success': True,
                'total_tracks': total,
                'completed_tracks': total,
                'successful': total,
                'failed': 0,
                'pending_tracks': [],
                'tracks': [],
                'rounds': 1,
            }

    manager = JobManager(Config(), Album(), str(tmp_path / 'jobs.json'))
    job, _ = manager.enqueue('album', {'artist': 'A', 'album': 'B',
                                       'tracks': [{'title': f'track {i}'} for i in range(10)]})
    assert job['progress_total'] == 10

    # Simulate a retry whose payload only carries remaining failures.
    job['payload'] = dict(job['payload'])
    job['payload']['pending_tracks'] = [{'title': 'track 9'}]
    manager._process(job)
    assert manager.album_manager.captured['total_tracks'] == 10
    assert manager.get_job(job['id'])['progress']['total_tracks'] == 10
    assert manager.get_job(job['id'])['progress']['completed_tracks'] <= manager.get_job(job['id'])['progress']['total_tracks']


def test_parent_progress_reaggregates_after_child_hook_update(tmp_path):
    class Config:
        def get_setting(self, key, default=None):
            return default

    manager = JobManager(Config(), None, str(tmp_path / 'jobs.json'))
    parent, _ = manager.enqueue('search', {'mode': 'all', 'count': 1})
    for total in (40, 23):
        child, _ = manager.enqueue('album', {'artist': 'A', 'album': str(total)},
                                   parent_id=parent['id'])
        manager.update_job(child['id'], progress={
            'phase': 'track', 'completed_tracks': 3, 'total_tracks': total})
    # A child progress hook writing onto the parent must not leave one
    # album's counts showing instead of the aggregate.
    manager.update_job(parent['id'], progress={
        'phase': 'track', 'completed_tracks': 3, 'total_tracks': 23})
    mirrored = manager.get_job(parent['id'])['progress']
    assert mirrored['completed_tracks'] == 6
    assert mirrored['total_tracks'] == 63


def test_parent_progress_keeps_run_grand_total_after_child_slice(tmp_path):
    """A child job's slice (its missing tracks) must not overwrite the
    parent run's grand total, or the bar flickers between the aggregate
    and one album's remaining count (regression: bar showed 1 of 5 while
    the log said track 1 of 19)."""
    class Config:
        def get_setting(self, key, default=None):
            return default

    manager = JobManager(Config(), None, str(tmp_path / 'jobs.json'))
    parent, _ = manager.enqueue('search', {'mode': 'all', 'count': 1})
    # The run-level callback publishes the grand total first (19 missing
    # tracks across every stale album).
    manager.update_job(parent['id'], progress={
        'phase': 'preparing download',
        'completed_tracks': 0,
        'total_tracks': 19,
    })
    # One child job reports only its own slice (5 missing tracks of this
    # album); the parent total must stay 19.
    child, _ = manager.enqueue('album', {'artist': 'A', 'album': 'B'},
                               parent_id=parent['id'])
    manager.update_job(child['id'], progress={
        'phase': 'track', 'completed_tracks': 1, 'total_tracks': 5})
    mirrored = manager.get_job(parent['id'])['progress']
    assert mirrored['completed_tracks'] == 1
    assert mirrored['total_tracks'] == 19


def test_same_kind_request_queues_while_other_kind_starts(tmp_path):
    class Config:
        def get_setting(self, key, default=None):
            return default

    manager = JobManager(Config(), None, str(tmp_path / 'jobs.json'))
    service = WantedSearchService(Config(), object(), job_manager=manager)
    assert service._run_locks['search'].acquire(blocking=False)
    try:
        queued = service.search(apply=True)
        assert queued.get('queued') is True
        assert queued.get('already_running') is False
        assert any(j.get('source') == 'wanted-ui'
                   for j in manager.list_jobs(limit=50))

        called = {}

        def fake_cleanup(**kwargs):
            called.update(kwargs)
            return {'success': True, 'started': True}

        service.cleanup_stale = fake_cleanup
        other = service.cleanup_stale(apply=True)
        assert other.get('started') is True
        assert called.get('apply') is True
    finally:
        service._run_locks['search'].release()


def test_run_progress_aggregates_across_albums_and_never_overruns_total(tmp_path):
    updates = []
    jobs = []

    class Service:
        def _set_active(self, kind=None, **payload):
            updates.append((kind, dict(payload)))

    def job_progress(progress=None, **changes):
        jobs.append(dict(progress or {}))

    service = Service()
    cb, state = WantedSearchService._aggregate_progress_callback(
        service, job_progress, index=1, total_albums=2,
        total_tracks=30, artist='A', album_title='Album1', kind='search',
    )

    cb('track', artist='A', album_title='Album1', album_id=1,
       completed_tracks=4, download_index=4, current_track=4, total_tracks=10)
    assert updates[-1][1]['current_track'] == 4
    assert updates[-1][1]['completed_tracks'] == 4
    assert updates[-1][1]['total_tracks'] == 30
    assert jobs[-1]['current_track'] == 4

    cb('track', artist='B', album_title='Album2', album_id=2,
       completed_tracks=6, download_index=6, current_track=6, total_tracks=10)
    assert updates[-1][1]['current_track'] == 10
    assert updates[-1][1]['completed_tracks'] == 10
    assert updates[-1][1]['total_tracks'] == 30

    cb('track', artist='B', album_title='Album2', album_id=2,
       completed_tracks=8, download_index=8, current_track=8, total_tracks=10)
    assert updates[-1][1]['current_track'] == 12
    assert updates[-1][1]['completed_tracks'] == 12
    assert updates[-1][1]['total_tracks'] == 30
    assert jobs[-1]['current_track'] == 12


def test_child_album_progress_mirrors_to_parent(tmp_path):
    class Config:
        def get_setting(self, key, default=None):
            return default

    manager = JobManager(Config(), None, str(tmp_path / 'jobs.json'))
    parent, _ = manager.enqueue('search', {'mode': 'all', 'count': 1})
    child, _ = manager.enqueue('album', {'artist': 'A', 'album': 'B'},
                               parent_id=parent['id'])
    manager.update_job(child['id'], progress={
        'phase': 'track', 'completed_tracks': 3, 'total_tracks': 10})
    mirrored = manager.get_job(parent['id'])['progress']
    assert mirrored['completed_tracks'] == 3
    assert mirrored['total_tracks'] == 10

    second, _ = manager.enqueue('album', {'artist': 'C', 'album': 'D'},
                                parent_id=parent['id'])
    manager.update_job(second['id'], progress={
        'phase': 'track', 'completed_tracks': 2, 'total_tracks': 5})
    mirrored = manager.get_job(parent['id'])['progress']
    assert mirrored['completed_tracks'] == 5
    assert mirrored['total_tracks'] == 15


def test_download_progress_is_isolated_per_job(tmp_path):
    manager = DownloadManager(str(tmp_path))
    manager.set_progress_context('job-a')
    manager._set_download_progress(source='ytsearch1:A',
                                   attempts=[{'source': 'scsearch1:A'}])
    manager.set_progress_context('job-b')
    manager._set_download_progress(source='ytsearch1:B', attempts=[])
    assert manager.get_download_progress('job-a')['source'] == 'ytsearch1:A'
    assert manager.get_download_progress('job-a')['attempts']
    assert manager.get_download_progress('job-b')['attempts'] == []
    manager._set_download_progress(source='ytsearch1:B2', attempts=[])
    assert manager.get_download_progress('job-a')['attempts']
    manager.reset_download_progress('job-a')
    assert manager.get_download_progress('job-a') == {}


def test_job_progress_merges_per_job_download_snapshot(tmp_path):
    class Config:
        def get_setting(self, key, default=None):
            return default

    class Download:
        def get_download_progress(self, key=None):
            assert key == 'job-1'
            return {'source': 'ytsearch1:A - B',
                    'status': 'trying',
                    'attempts': [{'source': 'scsearch1:A - B', 'status': 'failed'}]}

    class Album:
        download_manager = Download()

    manager = JobManager(Config(), Album(), str(tmp_path / 'jobs.json'))
    merged = manager._with_download_snapshot(
        'job-1', {'phase': 'track', 'current_track': 1})
    assert merged['download_source'] == 'ytsearch1:A - B'
    assert merged['download_status'] == 'trying'
    assert merged['download_attempts'][0]['status'] == 'failed'
    assert merged['current_track'] == 1


def test_job_log_keeps_source_and_attempt_snapshot(tmp_path):
    class Config:
        def get_setting(self, key, default=None):
            return default

    manager = JobManager(Config(), None, str(tmp_path / 'jobs.json'))
    job, _ = manager.enqueue('album', {'artist': 'A', 'album': 'B'})
    manager.update_job(job['id'], progress={
        'phase': 'download job running',
        'download_source': 'ytsearch1:A - B',
        'download_status': 'trying',
        'download_attempts': [{'source': 'scsearch1:A - B', 'status': 'failed'}],
    })
    entry = manager.get_job(job['id'])['log'][-1]
    assert entry['download_source'] == 'ytsearch1:A - B'
    assert entry['download_attempts'][0]['source'] == 'scsearch1:A - B'


def test_retry_failed_track_endpoint(tmp_path):
    from flask import Flask
    from extend.routes import register_routes

    class Config:
        def get_setting(self, key, default=None):
            return default

    class Stub:
        def __init__(self, *a, **k):
            pass

    manager = JobManager(Config(), None, str(tmp_path / 'jobs.json'))
    job, _ = manager.enqueue('album', {
        'artist': 'deadmau5', 'album': 'Get Scraped', 'album_id': 54609,
        'tracks': [{'title': 'Careless (acoustic)', 'trackId': 1824767,
                    'target_path': '/media/Music/Deadmau5/Get Scraped/15.mp3'}],
        'target_path': '/media/Music/Deadmau5',
    }, dedupe_key='album:old')
    manager.jobs[0]['status'] = 'failed'
    manager.jobs[0]['result'] = {'failures': [
        {'title': 'Careless (acoustic)', 'error': 'bot check'}]}
    manager._persist()

    app = Flask(__name__)
    register_routes(app=app, config_manager=Config(), lidarr_client=Stub,
                    download_manager=Stub(), audio_converter=Stub(),
                    source_manager=Stub(), auth_manager=Stub(),
                    request_manager=Stub(), album_manager=Stub(),
                    track_manager=Stub(), sources_api=Stub(), system_utils=Stub(),
                    job_manager=manager, wanted_search=None)
    with app.test_client() as client:
        response = client.post(f"/api/jobs/{job['id']}/retry-track",
                               json={'title': 'Careless (acoustic)'})
    assert response.status_code == 202
    data = response.get_json()
    assert data['success'] is True
    queued = manager.get_job(data['job']['id'])
    assert len(queued['payload']['tracks']) == 1
    assert queued['payload']['tracks'][0]['target_path'].endswith('15.mp3')
    assert queued['payload']['source'] == 'track-retry'


def test_job_worker_starts_configurable_pool(tmp_path):
    class Config:
        def get_setting(self, key, default=None):
            return True

    manager = JobManager(Config(), None, str(tmp_path / 'jobs.json'))
    manager.start_worker(poll_interval=0.1, workers=2)
    try:
        assert len(manager._threads) == 2
        assert all(thread.is_alive() for thread in manager._threads)
    finally:
        manager.stop_worker()
    assert manager._threads == []


def test_wanted_single_flight_queues_second_run_of_same_kind(tmp_path):
    class Config:
        def get_setting(self, key, default=None):
            return default

    manager = JobManager(Config(), None, str(tmp_path / 'jobs.json'))
    svc = _wanted_service(tmp_path, client=object())
    svc.job_manager = manager
    assert svc._run_locks['search'].acquire(blocking=False) is True
    try:
        queued = svc.search(album_ids=[1], apply=True)
        assert queued['queued'] is True
        assert queued['already_running'] is False
        jobs = manager.list_jobs(limit=10)
        assert len(jobs) == 1
        assert jobs[0]['kind'] == 'search'
        assert jobs[0]['payload']['album_ids'] == [1]
        # A cleanup uses its own slot and is never blocked by a search.
        assert svc._run_locks['cleanup'].acquire(blocking=False) is True
        svc._run_locks['cleanup'].release()
    finally:
        svc._run_locks['search'].release()
    again = _wanted_service(tmp_path, client=object()).search()
    assert not again.get('queued', False)


def test_queued_run_dispatches_when_slot_frees(tmp_path, monkeypatch):
    class Config:
        def get_setting(self, key, default=None):
            return default

    manager = JobManager(Config(), None, str(tmp_path / 'jobs.json'))
    svc = _wanted_service(tmp_path, client=object())
    svc.job_manager = manager
    assert svc._run_locks['cleanup'].acquire(blocking=False) is True
    queued = svc.cleanup_stale(record_ids=[11], apply=True)
    assert queued['queued'] is True
    svc._process_due_retries()
    assert manager.get_job(queued['job']['id'])['status'] == 'pending'
    calls = []
    monkeypatch.setattr(
        svc, 'cleanup_stale',
        lambda **kwargs: calls.append(kwargs) or {'success': True})
    svc._run_locks['cleanup'].release()
    svc._process_due_retries()
    assert calls and calls[0].get('record_ids') == [11]


def test_search_progress_does_not_pollute_cleanup_run(tmp_path):
    class Gapfill:
        def gapfill_album(self, aid, apply=True, source='', progress=None, **kwargs):
            progress('download job running', current_track=1, total_tracks=2)
            return {'status': 'succeeded', 'imported': 2}

    svc = _wanted_service(tmp_path, gapfill=Gapfill())
    svc._set_active(kind='search', run_job_id='x', phase='starting')
    svc._gapfill_album(10, apply=True, source='wanted-search-fallback', kind=SEARCH)
    assert svc.get_active('cleanup') is None
    assert svc.get_active('search')['phase'] == 'download job running'

    progress, _state = svc._aggregate_progress_callback(
        svc, None, 1, 1, 2, 'Artist', 'Album', kind='search')
    progress('track', download_index=1)
    assert svc.get_active('cleanup') is None
    assert svc.get_active('search')['current_track'] == 1


def test_wanted_service_tracks_two_concurrent_runs(tmp_path):
    svc = _wanted_service(tmp_path)
    svc._set_active(kind='search', phase='searching', scanned=2)
    svc._set_active(kind='cleanup', phase='cleaning', scanned=3)
    assert set(svc.get_actives()) == {'search', 'cleanup'}
    assert svc.get_active('search')['phase'] == 'searching'
    assert svc.get_active('cleanup')['phase'] == 'cleaning'
    svc._finish_active('completed', kind='search')
    assert 'cleanup' in svc.get_actives()
    assert svc.get_active('cleanup')['phase'] == 'cleaning'
    svc._finish_active('completed', kind='cleanup')
    assert svc.get_actives() == {}


def test_wanted_route_returns_202_when_run_queued():
    from flask import Flask
    from extend.routes import register_routes

    class Stub:
        def __init__(self, *a, **k):
            pass

    class Config:
        def get_config(self):
            return {'wanted_search_enabled': True}

    class QueuedWanted:
        def search(self, **kwargs):
            return {'success': True, 'queued': True, 'job': {'id': 'j1'}}

    app = Flask(__name__)
    register_routes(app=app, config_manager=Config(), lidarr_client=Stub,
                    download_manager=Stub(), audio_converter=Stub(),
                    source_manager=Stub(), auth_manager=Stub(),
                    request_manager=Stub(), album_manager=Stub(),
                    track_manager=Stub(), sources_api=Stub(), system_utils=Stub(),
                    job_manager=None, wanted_search=QueuedWanted())
    with app.test_client() as client:
        response = client.post('/api/wanted/search', json={'apply': True})
    assert response.status_code == 202
    assert response.get_json()['queued'] is True


def test_wanted_search_route_returns_409_when_busy():
    from flask import Flask
    from extend.routes import register_routes

    class Stub:
        def __init__(self, *a, **k):
            pass

    class Config:
        def get_config(self):
            return {'wanted_search_enabled': True, 'stale_cleanup_enabled': False}

    class BusyWanted:
        def search(self, **kwargs):
            return {'success': False, 'already_running': True,
                    'error': 'A wanted search or cleanup is already running',
                    'active': {'kind': 'cleanup'}}

    app = Flask(__name__)
    register_routes(app=app, config_manager=Config(), lidarr_client=Stub,
                    download_manager=Stub(), audio_converter=Stub(),
                    source_manager=Stub(), auth_manager=Stub(),
                    request_manager=Stub(), album_manager=Stub(),
                    track_manager=Stub(), sources_api=Stub(), system_utils=Stub(),
                    job_manager=None, wanted_search=BusyWanted())
    with app.test_client() as client:
        response = client.post('/api/wanted/search', json={'apply': False})
    assert response.status_code == 409
    assert response.get_json()['already_running'] is True


def test_stale_cleanup_can_use_lidarr_search_when_flag_false(tmp_path, monkeypatch):
    import extend.wanted_search as wanted_mod

    monkeypatch.setattr(wanted_mod.time, 'sleep', lambda *a, **k: None)
    calls = []

    class Client:
        def __init__(self):
            self.track_calls = 0

        def get_all_queue_records(self, page_size=200):
            return [{'id': 11, 'albumId': 10, 'downloadId': 'd1',
                     'title': 'Stalled',
                     'errorMessage': 'The download is stalled with no connections'}]

        def get_album_tracks(self, aid):
            self.track_calls += 1
            return [{'id': 1, 'hasFile': self.track_calls > 1}]

        def post_command(self, name, **body):
            calls.append((name, body))
            return {'id': 77}

        def get_command(self, cid):
            return {'status': 'completed'}

        def delete_queue_item(self, rid, **kwargs):
            calls.append(('delete', rid))
            return {'success': True}

    svc = _wanted_service(tmp_path, client=Client(), prefer_gapfill=False)
    report = svc.cleanup_stale(apply=True, wait_minutes=1)
    assert calls[0] == ('AlbumSearch', {'albumIds': [10]})
    assert report['counts']['deleted'] == 1


def test_gapfill_job_poll_reports_progress(monkeypatch):
    import extend.failed_imports as failed_mod
    from extend.failed_imports import FailedImportsRetry

    monkeypatch.setattr(failed_mod.time, 'sleep', lambda *a, **k: None)

    class Config:
        def get_config(self):
            return {'output_format': 'mp3', 'gapfill_job_timeout_minutes': 15}

    class Jobs:
        def __init__(self):
            self.n = 0

        def get_job(self, jid):
            self.n += 1
            return {'status': 'succeeded' if self.n > 1 else 'running'}

    phases = []
    svc = FailedImportsRetry(Config(), object(), None, None, Jobs())
    result = svc._poll_job('job-1',
                           progress=lambda phase, **kw: phases.append(phase),
                           timeout_s=5)
    assert result['status'] == 'succeeded'
    assert 'download job running' in phases


def test_download_manager_reports_source_attempts(monkeypatch, tmp_path):
    manager = DownloadManager(download_dir=str(tmp_path / 'downloads'))
    manager.reset_download_progress()

    calls = {'n': 0}

    def fake_download(source, artist, title, expected_duration=None):
        calls['n'] += 1
        if calls['n'] == 1:
            return {'success': False, 'error': 'DRM protected'}
        return {'success': True, 'file_path': str(tmp_path / 'song.mp3'),
                'duration': 180.0}

    monkeypatch.setattr(manager, '_download_from_source', fake_download)
    result = manager.download_track(
        'Artist', 'Song', album='Album',
        source_priorities=[{'name': 'YouTube Music', 'search': 'music.youtube.com',
                            'enabled': True},
                           {'name': 'SoundCloud', 'search': 'soundcloud.com',
                            'enabled': True}],
    )
    assert result['success'] is True
    progress = manager.get_download_progress()
    assert progress['title'] == 'Song'
    assert progress['album'] == 'Album'
    assert [a['status'] for a in progress['attempts']] == ['failed', 'success']
    assert progress['status'] == 'downloaded'


def test_wanted_list_exposes_artist_type_and_release(tmp_path):
    from extend.wanted_search import WantedSearchService

    class Client:
        def get_wanted_missing(self, page=1, page_size=200):
            return {'totalRecords': 1, 'records': [{
                'id': 77, 'artistId': 5,
                'artist': {'artistName': 'The Ocean'},
                'title': 'Aeolian', 'albumType': 'Album',
                'secondaryTypes': ['Compilation'],
                'releaseDate': '2026-01-02T00:00:00Z', 'monitored': True,
            }]}

    class Config:
        def get_config(self):
            return {'wanted_search_enabled': True}

    svc = WantedSearchService(Config(), Client(), str(tmp_path / 'state.json'))
    svc._client = Client()
    items = svc.get_wanted()
    assert items[0]['artist'] == 'The Ocean'
    assert items[0]['albumType'] == 'Album'
    assert items[0]['secondaryTypes'] == ['Compilation']
    assert items[0]['releaseDate'] == '2026-01-02T00:00:00Z'
    assert items[0]['albumId'] == 77


def test_stale_item_with_no_missing_tracks_is_skipped_with_reason(tmp_path, monkeypatch):
    import extend.wanted_search as wanted_mod

    monkeypatch.setattr(wanted_mod.time, 'sleep', lambda *a, **k: None)

    class Client:
        def get_all_queue_records(self, page_size=200):
            return [{'id': 11, 'albumId': 1746, 'downloadId': 'd1',
                     'title': 'Deftones - Gore',
                     'errorMessage': 'The download is stalled with no connections'}]

        def get_album_tracks(self, aid):
            return [{'id': 1, 'hasFile': True}]

        def post_command(self, *a, **k):
            raise AssertionError('nothing should be searched')

        def delete_queue_item(self, rid, **kwargs):
            deleted.append(rid)
            return {'success': True}

    deleted = []
    svc = _wanted_service(tmp_path, client=Client(), gapfill=object())
    report = svc.cleanup_stale(apply=True)
    assert report['counts']['kept'] == 0
    assert deleted == [11]
    assert report['counts']['deleted'] == 1
    assert 'already imported in Lidarr' in report['skipped'][0]['reason']


def test_wanted_search_creates_downloads_job(tmp_path):
    from extend.wanted_search import WantedSearchService

    class Config:
        def get_config(self):
            return {'wanted_search_enabled': True,
                    'wanted_search_timeout_minutes': 10,
                    'prefer_blissful_for_wanted': True}

    class Client:
        def get_wanted_missing(self, page=1, page_size=200):
            return {'totalRecords': 1, 'records': [{
                'id': 9, 'title': 'Album', 'artist': {'artistName': 'Artist'}}]}

        def get_album_tracks(self, aid):
            return [{'id': 1, 'hasFile': False}]

        def post_command(self, name, **body):
            return {'id': 5}

        def get_command(self, cid):
            return {'id': cid, 'status': 'completed', 'message': 'ok'}

    class Gapfill:
        def gapfill_album(self, aid, apply=True, source='', progress=None, **kwargs):
            return {'status': 'succeeded', 'imported': 1}

    class Jobs:
        def __init__(self):
            self.record = {}

        def enqueue(self, kind, payload, dedupe_key=None, **kwargs):
            self.record = {'id': 'job-1', 'kind': kind, 'payload': payload,
                           'status': 'pending'}
            return self.record, False

        def update_job(self, job_id, **changes):
            self.record.update(changes)
            return self.record

    jobs = Jobs()
    svc = WantedSearchService(Config(), Client(), str(tmp_path / 'state.json'),
                              gapfill=Gapfill(), job_manager=jobs)
    svc._client = Client()
    result = svc.search(apply=True)
    assert result['success'] is True
    assert jobs.record['kind'] == 'search'
    assert jobs.record['status'] == 'succeeded'
    assert jobs.record['progress']['phase'] == 'search finished'
    assert jobs.record['result']['blissful_fallback'] == 1


def test_cancel_active_stops_run_and_job(tmp_path):
    from extend.wanted_search import WantedSearchService

    class Config:
        def get_config(self):
            return {'wanted_search_enabled': True}

    class Jobs:
        def __init__(self):
            self.items = [{'id': 'j', 'status': 'running'}]

        def list_jobs(self, limit=100, include_children=False):
            return list(self.items)

        def cancel_job(self, jid):
            for job in self.items:
                if job['id'] == jid:
                    job['status'] = 'cancelled'
                    return True
            return False

    jobs = Jobs()
    svc = WantedSearchService(Config(), object(),
                              str(tmp_path / 'state.json'), job_manager=jobs)
    svc._set_active(kind='cleanup', phase='searching')
    svc._run_ids_for('cleanup').add(jobs.items[0]['id'])
    assert svc.cancel_active() is True
    assert svc._cancel_events['cleanup'].is_set()
    assert jobs.items[0]['status'] == 'cancelled'
    assert svc.get_active()['cancel_requested'] is True


def test_poll_job_stops_on_cancelled_or_missing_job(monkeypatch):
    import extend.failed_imports as failed_mod
    from extend.failed_imports import FailedImportsRetry

    monkeypatch.setattr(failed_mod.time, 'sleep', lambda *a, **k: None)

    class Config:
        def get_config(self):
            return {'gapfill_job_timeout_minutes': 15}

    class Jobs:
        def __init__(self, result):
            self.result = result

        def get_job(self, jid):
            return self.result

    svc = FailedImportsRetry(Config(), object(), None, None,
                             Jobs({'status': 'cancelled'}))
    assert svc._poll_job('j', timeout_s=5)['status'] == 'cancelled'

    # A deleted job (get_job -> None) must also stop, not poll to timeout.
    svc = FailedImportsRetry(Config(), object(), None, None, Jobs(None))
    assert svc._poll_job('j', timeout_s=5)['status'] == 'cancelled'


def test_child_jobs_hidden_and_log_mirrored_to_parent(tmp_path):
    from extend.job_manager import JobManager

    class Config:
        def get_setting(self, key, default=None):
            return default

    class Albums:
        def download_album(self, **kwargs):
            return {'success': True}

    manager = JobManager(Config(), Albums(), str(tmp_path / 'jobs.json'))
    parent, _ = manager.enqueue('cleanup', {'mode': 'stale-cleanup'})
    child, _ = manager.enqueue('album', {'album': 'X'}, parent_id=parent['id'])
    # Only the top-level cleanup job is listed.
    listed = manager.list_jobs()
    assert len(listed) == 1 and listed[0]['id'] == parent['id']
    assert len(manager.list_jobs(include_children=True)) == 2
    # Child log lines mirror into the parent so the Details pane shows all.
    manager.append_log(child['id'], 'child phase', artist='A')
    manager.update_job(child['id'], progress={'phase': 'downloaded'})
    parent_log = manager.get_job(parent['id'])['log']
    assert any(isinstance(line, dict) and line.get('phase') == 'child phase' for line in parent_log)
    assert any(isinstance(line, dict) and line.get('phase') == 'downloaded' for line in parent_log)


def test_cleanup_track_and_album_index_advance(tmp_path):
    """Album and track indices must grow with the run, never stuck at 0.

    Note: this exercises the aggregate callback directly.
    """
    from extend.wanted_search import WantedSearchService

    seen = []
    svc = WantedSearchService.__new__(WantedSearchService)
    svc._active = {}
    import threading
    svc._active_lock = threading.Lock()
    svc._set_active = lambda **kw: seen.append(kw)
    hook, state = svc._aggregate_progress_callback(
        svc, None, 3, 10, 48, 'Artist', 'Album')
    hook('downloading', download_download_index=7, verified=0)
    assert seen[-1]['album_index'] == 3
    assert seen[-1]['current_track'] == 7


def test_job_log_entry_is_pretty_printed(tmp_path):
    from extend.job_manager import JobManager

    class Config:
        def get_setting(self, key, default=None):
            return default

    class Albums:
        def download_album(self, **kwargs):
            return {'success': True}

    manager = JobManager(Config(), Albums(), str(tmp_path / 'jobs.json'))
    job, _ = manager.enqueue('album', {'album': 'X'})
    manager.update_job(job['id'], progress={
        'phase': 'download job running',
        'album_title': 'Secrets of the Magick Grimoire',
        'current_track': 0, 'total_tracks': 48, 'job_status': 'pending',
        'download_track': 'Swallowtail (demo)', 'download_status': 'trying',
        'attempts': [
            {'source': 'ytsearch1:...music.youtube.com', 'status': 'failed',
             'reason': 'No results found'},
            {'source': 'scsearch1:...', 'status': 'rejected',
             'reason': 'Duration mismatch'},
        ]})
    entry = manager.get_job(job['id'])['log'][0]
    assert isinstance(entry, dict)
    assert entry['phase'] == 'download job running'
    assert entry['album_title'] == 'Secrets of the Magick Grimoire'
    assert entry['download_track'] == 'Swallowtail (demo)'
    assert entry['download_status'] == 'trying'
    assert len(entry['attempts']) == 2
    assert entry['attempts'][1]['reason'] == 'Duration mismatch'
    assert JobManager._provider_label(entry['attempts'][0]['source']) == 'YouTube'


def test_job_log_is_verbose_and_deduplicates_polls(tmp_path):
    from extend.job_manager import JobManager

    class Config:
        def get_setting(self, key, default=None):
            return default

    class Albums:
        def download_album(self, **kwargs):
            return {'success': True}

    manager = JobManager(Config(), Albums(), str(tmp_path / 'jobs.json'))
    job, _ = manager.enqueue('album', {'album': 'X'})
    manager.update_job(job['id'], progress={
        'phase': 'trying source', 'download_source': 'ytsearch1:artist - track',
        'download_status': 'trying', 'attempts': [1, 2], 'pending': 3,
        'failure_reason': 'Duration mismatch'})
    log = manager.get_job(job['id'])['log']
    assert len(log) == 1
    entry = log[0]
    assert entry['download_source'] == 'ytsearch1:artist - track'
    assert entry['download_status'] == 'trying'
    assert entry['failure_reason'] == 'Duration mismatch'
    assert entry['attempts'] == [1, 2]
    # Identical consecutive poll lines are skipped.
    manager.update_job(job['id'], progress={
        'phase': 'trying source', 'download_source': 'ytsearch1:artist - track',
        'download_status': 'trying', 'attempts': [1, 2], 'pending': 3,
        'failure_reason': 'Duration mismatch'})
    assert len(manager.get_job(job['id'])['log']) == 1


def test_job_records_live_log_on_progress(tmp_path):
    from extend.job_manager import JobManager

    class Config:
        def get_setting(self, key, default=None):
            return default

    class Albums:
        def download_album(self, **kwargs):
            return {'success': True}

    manager = JobManager(Config(), Albums(), str(tmp_path / 'jobs.json'))
    job, _ = manager.enqueue('search', {'album': 'X'})
    manager.update_job(job['id'], status='running')
    manager.update_job(job['id'], progress={'phase': 'searching',
                                             'artist': 'A', 'album_title': 'X'})
    manager.append_log(job['id'], 'manual entry', verified=3)
    stored = manager.get_job(job['id'])
    log = stored['log']
    assert len(log) >= 3
    assert any(isinstance(line, dict) and (line.get('status') == 'running' or line.get('phase') == 'status: running') for line in log)
    assert any(isinstance(line, dict) and line.get('phase') == 'searching' for line in log)
    assert any(isinstance(line, dict) and line.get('phase') == 'manual entry' and line.get('verified') == 3 for line in log)
    assert stored['progress']['phase'] == 'searching'


def test_failed_job_records_per_track_rejection_reason(tmp_path):
    from extend.job_manager import JobManager

    class Config:
        def get_setting(self, key, default=None):
            return 7 if key == 'job_retention_days' else default

    class Albums:
        def download_album(self, **kwargs):
            return {
                'success': False,
                'error': 'Download failed',
                'successful': 0, 'failed': 1, 'total_tracks': 1,
                'tracks': [{
                    'title': 'Rare Demo', 'success': False,
                    'error': 'Could not find track from any source',
                    'attempts': [{'source': 'ytsearch1:Rare Demo',
                                  'status': 'failed', 'reason': 'no results'}],
                }],
            }

    manager = JobManager(Config(), Albums(), str(tmp_path / 'jobs.json'))
    job, _ = manager.enqueue('album', {'artist': 'A', 'album': 'B', 'tracks': []})
    manager._process(manager._next_pending())
    stored = manager.get_job(job['id'])
    assert 'Rare Demo' in stored['failure_reason']
    assert stored['result']['failures'][0]['error'] == 'Could not find track from any source'
    assert stored['result']['failures'][0]['attempts'][0]['source'].startswith('ytsearch1:')


def test_downloads_js_declares_failures_before_use():
    from pathlib import Path

    js = (Path(__file__).resolve().parents[1] / 'static' / 'js' /
          'downloads.js').read_text(encoding='utf-8')
    declaration = js.index('const failures = ')
    first_use = js.index('failures.length')
    assert declaration < first_use


def test_unknown_config_key_rejected_while_known_keys_still_save(tmp_path):
    """Regression (silent config drop): a brand-new/misspelled key used to
    return success while _validate_config quietly omitted it. It must now be
    rejected by name and nothing written, while known keys still save."""
    cfg_file = tmp_path / 'config.json'
    cm = ConfigManager(config_file=str(cfg_file))
    err = cm.validate_submission({'trackseer_username': 'PROBE_XY'})  # single-r typo
    assert err and 'trackseer_username' in err
    assert cm.save_config({'trackseer_username': 'PROBE_XY'}) is False
    assert not cfg_file.exists(), 'rejected save must not write config.json'
    # Correctly spelled, known keys are unaffected by the guard.
    assert cm.save_config({'trackseerr_username': 'real-user'}) is True
    assert cm.get_config()['trackseerr_username'] == 'real-user'


def test_get_config_masks_secret_like_keys_including_legacy_spelling(monkeypatch, tmp_path):
    """GET /api/config must mask any secret-like key, including a legacy or
    misspelled one that the old explicit allowlist would have leaked."""
    from flask import Flask
    from extend.routes import register_routes
    from extend.auth import install_auth

    token = 'topsecret-topsecret-topsecret-topsecret'
    monkeypatch.setenv('BLISSFUL_AUTH_TOKEN', token)
    cfg_file = tmp_path / 'config.json'
    # Unknown keys survive on load (config_schema.normalize_config), so a
    # legacy misspelling written straight to disk lands in the live config.
    cfg_file.write_text(json.dumps({
        'trackseer_password': 'legacy-leak',
        'trackseerr_password': 'real-secret',
        'lidarr_api_key': 'lidarr-key',
        'quality': 'high',
    }), encoding='utf-8')
    cfg = ConfigManager(config_file=str(cfg_file))
    app = Flask(__name__, template_folder=str(
        Path(__file__).resolve().parents[1] / 'templates'))
    install_auth(app, cfg)

    class Stub:
        def __init__(self, *a, **k):
            pass

        def check_ffmpeg(self):
            return True

        def check_ytdlp(self):
            return True

        def check_runtime_health(self):
            return {'js_runtime_available': False,
                    'pot_provider_reachable': False}

    register_routes(
        app=app, config_manager=cfg, lidarr_client=Stub,
        download_manager=Stub(), audio_converter=Stub(), source_manager=Stub(),
        auth_manager=Stub(), request_manager=Stub(), album_manager=Stub(),
        track_manager=Stub(), sources_api=Stub(), system_utils=Stub(),
        job_manager=None,
    )
    with app.test_client() as client:
        resp = client.get('/api/config',
                          headers={'Authorization': 'Bearer ' + token})
        assert resp.status_code == 200, resp.get_json()
        data = resp.get_json()
    # Secret-like keys are masked - including the legacy single-r spelling.
    assert data['trackseer_password'] == '***MASKED***'
    assert data['trackseerr_password'] == '***MASKED***'
    assert data['lidarr_api_key'] == '***MASKED***'
    # Non-secret keys are left intact.
    assert data['quality'] == 'high'


def test_source_manager_loads_full_extractor_catalog():
    """Regression (yt-dlp 2026.11 removed private _ALL_CLASSES): the source
    catalog must load via gen_extractor_classes(), not fall back to the
    4-item stub. Skipped only if yt-dlp itself is unimportable here."""
    try:
        import yt_dlp.extractor  # noqa: F401
    except Exception:
        pytest.skip('yt-dlp not importable in this environment')
    from extend.source_manager import SourceManager
    sources = SourceManager().get_all_extractors()
    assert len(sources) > 100, (
        f'expected the full yt-dlp extractor catalog, got {len(sources)} '
        '(fallback path - gen_extractor_classes import failed?)')


def test_source_manager_excludes_spotify_from_catalog():
    """Regression (spotify filtered by _VALID_URL, not just name/ie_key): the
    multi-service KnownDRMIE extractor lists open.spotify.com in its
    _VALID_URL, so a name-only filter would still surface it in a 'spotify'
    search. It must be dropped entirely: the search returns nothing and no
    catalog entry mentions spotify."""
    try:
        import yt_dlp.extractor  # noqa: F401
    except Exception:
        pytest.skip('yt-dlp not importable in this environment')
    from extend.source_manager import SourceManager
    manager = SourceManager()
    sources = manager.get_all_extractors()
    # A 'spotify' search must return nothing (spotify is metadata-only).
    assert manager.search_extractors('spotify') == []
    # No catalog entry may mention spotify in name, ie_key or description.
    leakers = [s for s in sources
               if 'spotify' in (s['name'] + s['ie_key'] + s['description']).lower()]
    assert not leakers, (
        f'spotify leaked into the source catalog: {leakers[:3]}')
def test_trackseerr_search_uses_discovery_endpoint(monkeypatch):
    """Search methods target /api/discovery/search; no /api/search/* remains."""
    from extend.trackseerr_client import TrackseerrClient

    client = TrackseerrClient('http://trackseerr:5250', username='user', password='***')
    captured = {}

    def fake_login():
        client._logged_in = True
        return {'success': True, 'user': {'id': 1}}

    def fake_get(path, params=None):
        captured['path'] = path
        captured['params'] = dict(params or {})
        return {'items': [], 'query': 'beatles', 'type': 'artist', 'count': 0}

    monkeypatch.setattr(client, 'login', fake_login)
    monkeypatch.setattr(client, '_get', fake_get)
    client.search_artists('beatles')
    assert captured['path'] == '/api/discovery/search'
    assert captured['params']['q'] == 'beatles'
    assert captured['params']['type'] == 'artist'
    assert 1 <= int(captured['params']['limit']) <= 50

    # No legacy /api/search/* path remains anywhere in the client.
    source = Path(__file__).resolve().parents[1] / 'extend' / 'trackseerr_client.py'
    assert '/api/search/' not in source.read_text(encoding='utf-8')


def test_trackseerr_search_albums_tracks_all_use_discovery_endpoint(monkeypatch):
    """All search variants target /api/discovery/search with their type param."""
    from extend.trackseerr_client import TrackseerrClient

    client = TrackseerrClient('http://trackseerr:5250', username='user', password='***')
    paths = []

    def fake_login():
        client._logged_in = True
        return {'success': True, 'user': {'id': 1}}

    def fake_get(path, params=None):
        paths.append((path, dict(params or {})))
        return {'items': [], 'query': 'x', 'type': 'all', 'count': 0}

    monkeypatch.setattr(client, 'login', fake_login)
    monkeypatch.setattr(client, '_get', fake_get)
    client.search_albums('abbey')
    client.search_tracks('come together')
    client.search_all('beatles')
    assert [path for path, _ in paths] == ['/api/discovery/search'] * 3
    assert paths[0][1]['type'] == 'album'
    assert paths[1][1]['type'] == 'track'
    assert paths[2][1]['type'] == 'all'


def test_trackseerr_search_artists_maps_discovery_response(monkeypatch):
    """Discovery items map to the shape the request UI and add_artist consume."""
    from extend.trackseerr_client import TrackseerrClient

    client = TrackseerrClient('http://trackseerr:5250', username='user', password='***')

    def fake_login():
        client._logged_in = True
        return {'success': True, 'user': {'id': 1}}

    def fake_get(path, params=None):
        assert path == '/api/discovery/search'
        assert params['type'] == 'artist'
        return payload

    monkeypatch.setattr(client, 'login', fake_login)
    monkeypatch.setattr(client, '_get', fake_get)

    payload = {
        'query': 'beatles',
        'type': 'artist',
        'count': 2,
        'items': [
            {
                'id': 'discovery-item-1',
                'item_type': 'artist',
                'title': 'The Beatles',
                'artist': 'The Beatles',
                'cover_url': 'https://example.com/beatles.jpg',
                'artist_discovery_id': 'ad-1',
                'library_artist_id': 'lib-1',
                'mbid': 'mbid-1',
                'track_count': 13,
                'status': 'available',
            },
            {'id': 'x', 'item_type': 'album', 'title': 'Not an artist'},
        ],
    }

    results = client.search_artists('beatles')
    assert len(results) == 1
    artist = results[0]
    assert artist['id'] == 'lib-1'
    assert artist['artistName'] == 'The Beatles'
    assert artist['foreignArtistId'] == 'ad-1'
    assert artist['mbid'] == 'mbid-1'
    assert artist['images'] == [{'url': 'https://example.com/beatles.jpg'}]
    assert artist['statistics']['albumCount'] == 13
    assert artist['item_type'] == 'artist'


def test_trackseerr_search_logs_in_once_per_client(monkeypatch):
    """Searching logs in with configured credentials and reuses the session."""
    from extend.trackseerr_client import TrackseerrClient

    client = TrackseerrClient('http://trackseerr:5250', username='user', password='***')
    calls = {'login': 0}

    def fake_login():
        calls['login'] += 1
        client._logged_in = True
        return {'success': True, 'user': {'id': 7}}

    def fake_get(path, params=None):
        return {'items': [], 'query': 'x', 'type': 'artist', 'count': 0}

    monkeypatch.setattr(client, 'login', fake_login)
    monkeypatch.setattr(client, '_get', fake_get)
    client.search_artists('a')
    client.search_artists('b')
    assert calls['login'] == 1


def test_trackseerr_search_requires_credentials():
    """Searching without configured credentials fails clearly instead of 401ing."""
    from extend.trackseerr_client import TrackseerrClient

    client = TrackseerrClient('http://trackseerr:5250')
    try:
        client.search_artists('anything')
    except RuntimeError as exc:
        assert 'username and password' in str(exc)
    else:
        raise AssertionError('expected RuntimeError for missing credentials')
