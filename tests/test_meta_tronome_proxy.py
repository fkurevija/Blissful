"""Tests for the opt-in meta-tronome metadata proxy wiring.

When ``meta_tronome_enabled`` is set AND a URL is configured, the three
metadata clients route MusicBrainz/Discogs/AcoustID requests through
``<url>/proxy/<service><path>`` and skip their own rate limiter (the proxy
owns limiting). Otherwise they fall back to direct calls with the local
limiter. Enabling without a URL (or a URL without enabling) means direct.
"""

import sys
from pathlib import Path

import pytest

APP_DIR = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(APP_DIR))

from extend import meta_tronome  # noqa: E402
from extend.acoustid_client import AcoustIDClient  # noqa: E402
from extend.config_manager import ConfigManager  # noqa: E402
from extend.discogs_client import DiscogsClient  # noqa: E402
from extend.musicbrainz_client import MusicBrainzClient  # noqa: E402


MB_URL = 'https://musicbrainz.org/ws/2/recording'
DG_URL = 'https://api.discogs.com/database/search'
AC_URL = 'https://api.acoustid.org/v2/lookup'

MB_PROXY = 'http://proxy:8080/proxy/musicbrainz/recording'
DG_PROXY = 'http://proxy:8080/proxy/discogs/database/search'
AC_PROXY = 'http://proxy:8080/proxy/acoustid/v2/lookup'

MB_SERVICE = 'musicbrainz.org'
DG_SERVICE = 'api.discogs.com'
AC_SERVICE = 'api.acoustid.org'


@pytest.fixture(autouse=True)
def _allow_test_proxy(monkeypatch):
    # The stub proxy hostname must not trip the SSRF allowlist.
    monkeypatch.setenv("META_TRONOME_ALLOWED_HOSTS", "proxy")


class FakeLimiter:
    """Records limiter calls instead of touching the shared state file."""

    def __init__(self):
        self.acquired = []
        self.recorded = []
        self.backed_off = []

    def acquire(self, service):
        self.acquired.append(service)

    def record_request(self, service):
        self.recorded.append(service)

    def record_backoff(self, service, seconds):
        self.backed_off.append((service, seconds))


class FakeResponse:
    def __init__(self, payload=None, status_code=200):
        self.status_code = status_code
        self._payload = payload if payload is not None else {}

    def json(self):
        return self._payload


def _fake_limiter(client):
    limiter = FakeLimiter()
    client._rate_limiter = limiter
    return limiter


def _capture_get(captured, response):
    def fake_get(url, params=None, headers=None, timeout=None):
        captured['url'] = url
        return response
    return fake_get


def _capture_post(captured, response):
    def fake_post(url, data=None, headers=None, timeout=None):
        captured['url'] = url
        return response
    return fake_post


def _capture_pinned(response, captured=None):
    if captured is None:
        captured = {}

    def fake(method, url, *, params=None, data=None, headers=None, timeout=None):
        captured['url'] = url
        captured['method'] = method
        captured['params'] = params
        captured['data'] = data
        return response
    return fake, captured


MB_PAYLOAD = {'recordings': [{
    'id': 'rec1', 'title': 'Song', 'length': 200000,
    'artist-credit': [{'artist': {'name': 'Artist'}}],
    'releases': [{'title': 'Album', 'date': '2020-01-01'}],
}]}

DG_PAYLOAD = {'results': [{
    'id': 123, 'title': 'Artist - Album', 'year': 2020,
    'uri': '/release/123', 'label': ['Label'],
}]}

AC_PAYLOAD = {'results': [{
    'id': 'res1', 'score': 0.95,
    'recordings': [{'id': 'rec1', 'title': 'Song', 'artists': [{'name': 'Artist'}],
                   'releasegroups': [{'title': 'Album'}], 'duration': 200}],
}]}


# --------------------------------------------------------------------------
# MusicBrainz
# --------------------------------------------------------------------------

def test_mb_proxy_routes_and_bypasses_limiter(monkeypatch):
    client = MusicBrainzClient({'meta_tronome_enabled': True,
                               'meta_tronome_url': 'http://proxy:8080/'})
    limiter = _fake_limiter(client)
    captured = {}
    fake, captured = _capture_pinned(FakeResponse(MB_PAYLOAD), captured)
    monkeypatch.setattr(meta_tronome, "pinned_request", fake)

    meta = client.resolve_track('Artist', 'Song', album='Album')
    assert captured['url'] == MB_PROXY  # trailing slash on the base is normalized
    assert limiter.acquired == [] and limiter.recorded == []
    assert meta['artist'] == 'Artist' and meta['album'] == 'Album'


def test_mb_direct_uses_local_limiter(monkeypatch):
    client = MusicBrainzClient({})
    limiter = _fake_limiter(client)
    captured = {}
    monkeypatch.setattr('requests.get', _capture_get(captured, FakeResponse(MB_PAYLOAD)))

    client.resolve_track('Artist', 'Song')
    assert captured['url'] == MB_URL
    assert limiter.acquired == [MB_SERVICE]
    assert limiter.recorded == [MB_SERVICE]


@pytest.mark.parametrize('overrides', [
    {'meta_tronome_enabled': True, 'meta_tronome_url': ''},                     # enabled, no URL
    {'meta_tronome_enabled': False, 'meta_tronome_url': 'http://proxy:8080'},   # URL, not enabled
])
def test_mb_proxy_requires_both_enabled_and_url(monkeypatch, overrides):
    client = MusicBrainzClient(dict(overrides))
    limiter = _fake_limiter(client)
    captured = {}
    monkeypatch.setattr('requests.get', _capture_get(captured, FakeResponse(MB_PAYLOAD)))

    client.resolve_track('Artist', 'Song')
    assert captured['url'] == MB_URL
    assert limiter.acquired == [MB_SERVICE]


def test_mb_proxy_429_does_not_backoff_locally(monkeypatch):
    client = MusicBrainzClient({'meta_tronome_enabled': True,
                               'meta_tronome_url': 'http://proxy:8080'})
    limiter = _fake_limiter(client)
    monkeypatch.setattr(
        meta_tronome, "pinned_request",
        lambda *a, **k: FakeResponse(status_code=429),
    )

    assert client.resolve_track('Artist', 'Song') is None
    assert limiter.acquired == [] and limiter.backed_off == []


def test_mb_direct_429_records_backoff(monkeypatch):
    client = MusicBrainzClient({})
    limiter = _fake_limiter(client)
    monkeypatch.setattr('requests.get', lambda *a, **k: FakeResponse(status_code=429))

    assert client.resolve_track('Artist', 'Song') is None
    assert limiter.backed_off == [(MB_SERVICE, 60)]


def test_mb_throttle_respects_proxy(monkeypatch):
    proxied = MusicBrainzClient({'meta_tronome_enabled': True,
                                'meta_tronome_url': 'http://proxy:8080'})
    limiter = _fake_limiter(proxied)
    proxied._throttle()
    assert limiter.acquired == []

    direct = MusicBrainzClient({})
    limiter2 = _fake_limiter(direct)
    direct._throttle()
    assert limiter2.acquired == [MB_SERVICE]


# --------------------------------------------------------------------------
# Discogs
# --------------------------------------------------------------------------

def _dg_client(**overrides):
    cfg = {'discogs_token': 'test-token', 'meta_tronome_enabled': False,
           'meta_tronome_url': ''}
    cfg.update(overrides)
    return DiscogsClient(cfg)


def test_dg_proxy_routes_and_bypasses_limiter(monkeypatch):
    client = _dg_client(meta_tronome_enabled=True, meta_tronome_url='http://proxy:8080')
    limiter = _fake_limiter(client)
    captured = {}
    fake, captured = _capture_pinned(FakeResponse(DG_PAYLOAD), captured)
    monkeypatch.setattr(meta_tronome, "pinned_request", fake)

    meta = client.resolve_track('Artist', 'Song', album='Album', year=2020)
    assert captured['url'] == DG_PROXY
    assert limiter.acquired == [] and limiter.recorded == []
    assert meta['discogs_id'] == 123 and meta['album'] == 'Album'


def test_dg_direct_uses_local_limiter(monkeypatch):
    client = _dg_client()
    limiter = _fake_limiter(client)
    captured = {}
    monkeypatch.setattr('requests.get', _capture_get(captured, FakeResponse(DG_PAYLOAD)))

    client.resolve_track('Artist', 'Song')
    assert captured['url'] == DG_URL
    assert limiter.acquired == [DG_SERVICE]
    assert limiter.recorded == [DG_SERVICE]


def test_dg_proxy_429_does_not_backoff_locally(monkeypatch):
    client = _dg_client(meta_tronome_enabled=True, meta_tronome_url='http://proxy:8080')
    limiter = _fake_limiter(client)
    monkeypatch.setattr(
        meta_tronome, "pinned_request",
        lambda *a, **k: FakeResponse(status_code=429),
    )

    assert client.resolve_track('Artist', 'Song') is None
    assert limiter.acquired == [] and limiter.backed_off == []


# --------------------------------------------------------------------------
# AcoustID
# --------------------------------------------------------------------------

def _ac_client(**overrides):
    cfg = {'acoustid_api_key': 'test-key', 'meta_tronome_enabled': False,
           'meta_tronome_url': ''}
    cfg.update(overrides)
    return AcoustIDClient(cfg)


def test_ac_proxy_routes_and_bypasses_limiter(monkeypatch):
    client = _ac_client(meta_tronome_enabled=True, meta_tronome_url='http://proxy:8080')
    limiter = _fake_limiter(client)
    captured = {}
    fake, captured = _capture_pinned(FakeResponse(AC_PAYLOAD), captured)
    monkeypatch.setattr(meta_tronome, "pinned_request", fake)

    meta = client.lookup('fingerprint', 200)
    assert captured['url'] == AC_PROXY
    assert limiter.acquired == [] and limiter.recorded == []
    assert meta['recording_id'] == 'rec1' and meta['score'] == 0.95


def test_ac_direct_uses_local_limiter(monkeypatch):
    client = _ac_client()
    limiter = _fake_limiter(client)
    captured = {}
    monkeypatch.setattr('requests.post', _capture_post(captured, FakeResponse(AC_PAYLOAD)))

    client.lookup('fingerprint', 200)
    assert captured['url'] == AC_URL
    assert limiter.acquired == [AC_SERVICE]
    assert limiter.recorded == [AC_SERVICE]


def test_ac_proxy_429_does_not_backoff_locally(monkeypatch):
    client = _ac_client(meta_tronome_enabled=True, meta_tronome_url='http://proxy:8080')
    limiter = _fake_limiter(client)
    monkeypatch.setattr('requests.post', lambda *a, **k: FakeResponse(status_code=429))

    assert client.lookup('fingerprint', 200) is None
    assert limiter.acquired == [] and limiter.backed_off == []


# --------------------------------------------------------------------------
# Config defaults + env override
# --------------------------------------------------------------------------

def test_meta_tronome_defaults_off_and_empty_url():
    cfg = ConfigManager(
        config_file=str(Path(__file__).parent / 'missing-config.json')).get_config()
    assert cfg['meta_tronome_enabled'] is False
    assert cfg['meta_tronome_url'] == ''


def test_meta_tronome_env_overrides(monkeypatch, tmp_path):
    monkeypatch.setenv('META_TRONOME_ENABLED', 'true')
    monkeypatch.setenv('META_TRONOME_URL', 'http://proxy:8080')
    cfg = ConfigManager(config_file=str(tmp_path / 'config.json')).get_config()
    assert cfg['meta_tronome_enabled'] is True
    assert cfg['meta_tronome_url'] == 'http://proxy:8080'
    monkeypatch.delenv('META_TRONOME_ENABLED')
    monkeypatch.delenv('META_TRONOME_URL')