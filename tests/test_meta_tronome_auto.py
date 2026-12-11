"""Tests for Blissful auto mode (stack marker) + D2 fallback (Piece B).

Covers the resolver (explicit / direct / auto-up / auto-down) and that the
clients route through it, including the once-per-config notification on an
auto-mode fallback.
"""

import pytest

from extend import meta_tronome
from extend.discogs_client import DiscogsClient
from extend.musicbrainz_client import MusicBrainzClient


@pytest.fixture(autouse=True)
def _clean(monkeypatch):
    meta_tronome.reset_resolution()
    monkeypatch.delenv(meta_tronome.AUTO_ENV, raising=False)
    # Fixtures use short hostnames for stub endpoints; allow them so SSRF
    # validation does not reject the test setup itself.
    monkeypatch.setenv("META_TRONOME_ALLOWED_HOSTS", "p,s,meta-tronome")
    yield
    meta_tronome.reset_resolution()


def _down(monkeypatch):
    monkeypatch.setattr(meta_tronome, "reachable", lambda url, timeout=5.0: False)


def _up(monkeypatch):
    monkeypatch.setattr(meta_tronome, "reachable", lambda url, timeout=5.0: True)


def test_explicit_proxies(monkeypatch):
    monkeypatch.delenv(meta_tronome.AUTO_ENV, raising=False)
    use_proxy, base = meta_tronome.resolve(True, "http://p:1")
    assert use_proxy is True and base == "http://p:1"


def test_direct_when_disabled(monkeypatch):
    monkeypatch.delenv(meta_tronome.AUTO_ENV, raising=False)
    use_proxy, base = meta_tronome.resolve(False, "")
    assert use_proxy is False and base == ""


def test_auto_up_uses_stack_default(monkeypatch):
    monkeypatch.setenv(meta_tronome.AUTO_ENV, "1")
    _up(monkeypatch)
    use_proxy, base = meta_tronome.resolve(False, "")
    assert use_proxy is True and base == meta_tronome.DEFAULT_STACK_URL


def test_auto_down_falls_back_direct(monkeypatch):
    monkeypatch.setenv(meta_tronome.AUTO_ENV, "1")
    _down(monkeypatch)
    notices = []
    use_proxy, base = meta_tronome.resolve(False, "", notify=notices.append)
    assert use_proxy is False and base == ""
    assert len(notices) == 1 and "unreachable" in notices[0]


def test_auto_down_notifies_once(monkeypatch):
    monkeypatch.setenv(meta_tronome.AUTO_ENV, "1")
    _down(monkeypatch)
    notices = []
    meta_tronome.resolve(False, "", notify=notices.append)
    meta_tronome.resolve(False, "", notify=notices.append)
    assert len(notices) == 1  # cached, not re-notified


def test_client_auto_uses_stack_default(monkeypatch):
    monkeypatch.setenv(meta_tronome.AUTO_ENV, "1")
    _up(monkeypatch)
    c = MusicBrainzClient({"meta_tronome_enabled": False, "meta_tronome_url": ""})
    assert c._meta_tronome_active() is True
    assert c._meta_tronome_url(
        "https://musicbrainz.org/ws/2/recording", "musicbrainz", "/recording"
    ) == f"{meta_tronome.DEFAULT_STACK_URL}/proxy/musicbrainz/recording"


def test_client_direct_when_disabled(monkeypatch):
    monkeypatch.delenv(meta_tronome.AUTO_ENV, raising=False)
    c = MusicBrainzClient({})
    assert c._meta_tronome_active() is False
    assert c._meta_tronome_url(
        "https://musicbrainz.org/ws/2/recording", "musicbrainz", "/recording"
    ) == "https://musicbrainz.org/ws/2/recording"


def test_client_explicit_unchanged(monkeypatch):
    monkeypatch.delenv(meta_tronome.AUTO_ENV, raising=False)
    c = DiscogsClient({"meta_tronome_enabled": True, "meta_tronome_url": "http://p:2"})
    assert c._meta_tronome_active() is True
    assert c._meta_tronome_url(
        "https://api.discogs.com/database/search", "discogs", "/database/search"
    ) == "http://p:2/proxy/discogs/database/search"


def test_client_auto_down_falls_back(monkeypatch):
    monkeypatch.setenv(meta_tronome.AUTO_ENV, "1")
    _down(monkeypatch)
    c = DiscogsClient({})
    assert c._meta_tronome_active() is False
    assert c._meta_tronome_url(
        "https://api.discogs.com/database/search", "discogs", "/database/search"
    ) == "https://api.discogs.com/database/search"


# --------------------------------------------------------------------------
# (B) active-passive failover over ordered endpoints (META_TRONOME_URLS)
# --------------------------------------------------------------------------

def _reachable_only(up_urls):
    def _r(url, timeout=5.0):
        return url in up_urls
    return _r


def test_failover_prefers_primary(monkeypatch):
    monkeypatch.delenv(meta_tronome.AUTO_ENV, raising=False)
    monkeypatch.setattr(meta_tronome, "reachable", _reachable_only({"http://p:1"}))
    use_proxy, base = meta_tronome.resolve(True, "http://p:1",
                                           urls=["http://p:1", "http://s:1"])
    assert use_proxy is True and base == "http://p:1"


def test_failover_uses_standby_when_primary_down(monkeypatch):
    monkeypatch.delenv(meta_tronome.AUTO_ENV, raising=False)
    monkeypatch.setattr(meta_tronome, "reachable", _reachable_only({"http://s:1"}))
    use_proxy, base = meta_tronome.resolve(True, "http://p:1",
                                           urls=["http://p:1", "http://s:1"])
    assert use_proxy is True and base == "http://s:1"


def test_failover_both_down_falls_direct(monkeypatch):
    monkeypatch.delenv(meta_tronome.AUTO_ENV, raising=False)
    notices = []
    monkeypatch.setattr(meta_tronome, "reachable", lambda url, timeout=5.0: False)
    use_proxy, base = meta_tronome.resolve(True, "http://p:1", notify=notices.append,
                                           urls=["http://p:1", "http://s:1"])
    assert use_proxy is False and base == ""
    assert len(notices) == 1 and "unreachable" in notices[0]


def test_single_explicit_not_probed(monkeypatch):
    # (A) default: a single explicit endpoint is not probed and does not failover.
    monkeypatch.delenv(meta_tronome.AUTO_ENV, raising=False)
    def boom(*a, **k):
        raise AssertionError("single explicit endpoint must not probe")
    monkeypatch.setattr(meta_tronome, "reachable", boom)
    use_proxy, base = meta_tronome.resolve(True, "http://p:1")
    assert use_proxy is True and base == "http://p:1"


def test_client_failover_via_config(monkeypatch):
    monkeypatch.delenv(meta_tronome.AUTO_ENV, raising=False)
    monkeypatch.setattr(meta_tronome, "reachable", _reachable_only({"http://s:1"}))
    c = DiscogsClient({"meta_tronome_enabled": True, "meta_tronome_url": "http://p:1",
                       "meta_tronome_urls": "http://p:1,http://s:1"})
    assert c._meta_tronome_active() is True
    assert c._meta_tronome_url("https://api.discogs.com/database/search", "discogs",
                              "/database/search") == "http://s:1/proxy/discogs/database/search"
