"""Tests for meta-tronome connection validation (save guard + Test button)."""
from flask import Flask

from extend import meta_tronome
from extend.routes import register_routes


class _FakeResp:
    def __init__(self, status, body=b""):
        self.status = status
        self._body = body

    def read(self, n=-1):
        return self._body

    def getcode(self):
        return self.status

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


def _patch_urlopen(monkeypatch, *, status=200, body=b'{"status": "ok"}', exc=None):
    def fake_urlopen(req, timeout=None, *a, **kw):
        if exc is not None:
            raise exc
        return _FakeResp(status, body)

    monkeypatch.setattr(meta_tronome.urllib.request, "urlopen", fake_urlopen)


# --- probe / validate unit tests ---

def test_probe_accepts_ok_health(monkeypatch):
    _patch_urlopen(monkeypatch, status=200, body=b'{"status": "ok"}')
    ok, msg = meta_tronome.probe("http://proxy:8080")
    assert ok is True
    assert "Connected" in msg


def test_probe_rejects_non_ok_status(monkeypatch):
    _patch_urlopen(monkeypatch, status=200, body=b'{"status": "degraded"}')
    ok, msg = meta_tronome.probe("http://proxy:8080")
    assert ok is False
    assert "did not report ok" in msg


def test_probe_rejects_http_error(monkeypatch):
    _patch_urlopen(monkeypatch, status=503, body=b"down")
    ok, msg = meta_tronome.probe("http://proxy:8080")
    assert ok is False
    assert "HTTP 503" in msg


def test_probe_rejects_non_json(monkeypatch):
    _patch_urlopen(monkeypatch, status=200, body=b"not json")
    ok, msg = meta_tronome.probe("http://proxy:8080")
    assert ok is False
    assert "valid JSON" in msg


def test_probe_rejects_unreachable(monkeypatch):
    _patch_urlopen(monkeypatch, exc=OSError("connection refused"))
    ok, msg = meta_tronome.probe("http://proxy:8080")
    assert ok is False
    assert "Could not reach" in msg


def test_probe_rejects_missing_scheme():
    ok, msg = meta_tronome.probe("proxy:8080")
    assert ok is False
    assert "scheme" in msg


def test_probe_rejects_empty():
    ok, msg = meta_tronome.probe("   ")
    assert ok is False
    assert "Please enter" in msg


def test_validate_disabled_needs_nothing():
    ok, msg = meta_tronome.validate(False, "")
    assert ok is True
    assert msg == ""


def test_validate_enabled_without_url():
    ok, msg = meta_tronome.validate(True, "   ")
    assert ok is False
    assert "no URL" in msg


def test_validate_enabled_with_reachable_url(monkeypatch):
    _patch_urlopen(monkeypatch, status=200, body=b'{"status": "ok"}')
    ok, _ = meta_tronome.validate(True, "http://proxy:8080")
    assert ok is True


def test_validate_enabled_with_unreachable_url(monkeypatch):
    _patch_urlopen(monkeypatch, exc=OSError("refused"))
    ok, _ = meta_tronome.validate(True, "http://proxy:8080")
    assert ok is False


# --- /api/config save guard ---

class _FakeConfigManager:
    def __init__(self):
        self.saved = None

    def get_config(self):
        return {}

    def save_config(self, cfg):
        self.saved = dict(cfg)
        return True


def _client(cm):
    app = Flask(__name__)
    # save_config only needs config_manager; the other deps are unused by it.
    register_routes(app, cm, *([None] * 12))
    return app.test_client()


def _post(client, payload):
    return client.post('/api/config', json=payload)


def test_save_allows_disabled_proxy_without_url():
    cm = _FakeConfigManager()
    r = _post(_client(cm), {'meta_tronome_enabled': False, 'meta_tronome_url': ''})
    assert r.status_code == 200
    assert r.get_json()['success'] is True
    assert cm.saved['meta_tronome_enabled'] is False


def test_save_rejects_enabled_proxy_without_url():
    cm = _FakeConfigManager()
    r = _post(_client(cm), {'meta_tronome_enabled': True, 'meta_tronome_url': ''})
    assert r.status_code == 400
    assert 'no URL' in r.get_json()['error']
    assert cm.saved is None


def test_save_rejects_unreachable_proxy(monkeypatch):
    cm = _FakeConfigManager()
    monkeypatch.setattr(meta_tronome, 'probe', lambda url, timeout=None: (False, 'Could not reach.'))
    r = _post(_client(cm), {'meta_tronome_enabled': True, 'meta_tronome_url': 'http://proxy:8080'})
    assert r.status_code == 400
    assert 'Could not reach' in r.get_json()['error']
    assert cm.saved is None


def test_save_accepts_reachable_proxy(monkeypatch):
    cm = _FakeConfigManager()
    monkeypatch.setattr(meta_tronome, 'probe', lambda url, timeout=None: (True, 'Connected'))
    r = _post(_client(cm), {'meta_tronome_enabled': True, 'meta_tronome_url': 'http://proxy:8080'})
    assert r.status_code == 200
    assert r.get_json()['success'] is True
    assert cm.saved['meta_tronome_url'] == 'http://proxy:8080'