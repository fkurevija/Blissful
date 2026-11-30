"""Hardening regression tests for the 2026-11-30 architecture review.

Each test pins behaviour that was broken before the corresponding fix. They
are deliberately small and self-contained so a failure names one invariant.
"""

import json
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

import pytest

APP_DIR = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(APP_DIR))

from flask import Flask  # noqa: E402

from extend.auth_manager import AuthManager  # noqa: E402
from extend.config_manager import ConfigManager  # noqa: E402
from extend.failed_imports import FailedImportsRetry  # noqa: E402
from extend.job_manager import JobManager  # noqa: E402
from extend.routes import register_routes  # noqa: E402
from extend.wanted_search import WantedSearchService  # noqa: E402


class _Config:
    def get_config(self):
        return {
            'wanted_search_enabled': True,
            'stale_cleanup_enabled': False,
            'stale_cleanup_interval_hours': 6,
            'stale_cleanup_wait_minutes': 10,
            'prefer_blissful_for_stale': True,
            'wanted_search_timeout_minutes': 10,
            'prefer_blissful_for_wanted': True,
            'stale_cleanup_remove_from_client': True,
        }

    def get_setting(self, key, default=None):
        return default


def _svc(tmp_path, client=None, gapfill=None, manager=None):
    svc = WantedSearchService(_Config(), client or object(),
                              str(tmp_path / 'wanted-state.json'),
                              gapfill=gapfill, job_manager=manager)
    if client is not None:
        svc._client = client
    return svc


def _imported_job_manager(tmp_path):
    manager = JobManager(_Config(), None, str(tmp_path / 'jobs.json'))
    job, _ = manager.enqueue('album', {'album_id': 10, 'artist': 'A', 'album': 'B'})
    manager.jobs[0]['status'] = 'succeeded'
    manager.jobs[0]['finished_at'] = datetime.now(timezone.utc).isoformat()
    manager._persist()
    return manager


class _StaleClient:
    def __init__(self, delete_result=None):
        self.deleted = []
        self.delete_result = delete_result or {'success': True}

    def get_all_queue_records(self, page_size=200):
        return [{'id': 11, 'albumId': 10, 'downloadId': 'd1', 'title': 'B',
                 'errorMessage': 'The download is stalled with no connections'}]

    def get_album_tracks(self, aid):
        return [{'title': 't1', 'hasFile': True}]

    def delete_queue_item(self, rid, **kwargs):
        self.deleted.append(rid)
        return self.delete_result


class _NoGapfill:
    def gapfill_album(self, aid, apply=True, source='', progress=None, **kwargs):
        return {'status': 'succeeded', 'imported': 1}


# --- #2: dry-run stale cleanup must never delete Lidarr queue rows ---------
def test_dry_run_cleanup_never_deletes_queue_rows(tmp_path):
    client = _StaleClient()
    svc = _svc(tmp_path, client=client, gapfill=_NoGapfill(),
               manager=_imported_job_manager(tmp_path))
    report = svc.cleanup_stale(apply=False, wait_minutes=1)
    assert client.deleted == []
    assert report['counts']['deleted'] == 0


# --- #3: env-sourced secrets must never be persisted to config.json --------
def test_env_sourced_secret_is_not_written_to_disk(monkeypatch, tmp_path):
    monkeypatch.setenv('BLISSFUL_AUTH_TOKEN', 'env-only-token')
    path = tmp_path / 'config.json'
    cfg = ConfigManager(config_file=str(path))
    assert cfg.get_config()['auth_token'] == 'env-only-token'
    assert cfg.save_config({'quality': '192k'}) is True
    on_disk = json.loads(path.read_text(encoding='utf-8'))
    assert on_disk.get('auth_token', '') != 'env-only-token'
    assert 'env-only-token' not in path.read_text(encoding='utf-8')


# --- #4: masked keys round-trip as preserve-existing -----------------------
@pytest.mark.parametrize('key', ['lidarr_api_key', 'jellyfin_api_key', 'emby_api_key'])
def test_masked_key_round_trips_as_preserve_existing(tmp_path, key):
    path = tmp_path / 'config.json'
    cfg = ConfigManager(config_file=str(path))
    assert cfg.save_config({key: 'real-secret'}) is True
    # /api/config masks it; a stale client posts the mask straight back.
    assert cfg.save_config({key: '***MASKED***'}) is True
    on_disk = json.loads(path.read_text(encoding='utf-8'))
    assert on_disk[key] == 'real-secret'
    assert cfg.get_config()[key] == 'real-secret'


# --- #5: a failed Lidarr DELETE must not be counted as deleted -------------
def test_failed_lidarr_delete_is_recorded_as_failure(tmp_path):
    client = _StaleClient(delete_result={'success': False, 'error': 'boom'})
    svc = _svc(tmp_path, client=client, gapfill=_NoGapfill())
    report = svc.cleanup_stale(apply=True, wait_minutes=1)
    assert report['counts']['deleted'] == 0
    assert client.deleted == [11]
    assert any('boom' in str(item) for item in report['errors'])
    assert 11 in report['kept']


# --- #6: run kind must be explicit at write sites --------------------------
def test_run_kind_is_explicit_for_active_writes(tmp_path):
    svc = _svc(tmp_path)
    svc._coordinator.begin('search')
    svc._coordinator.begin('cleanup')
    with pytest.raises(TypeError):
        svc._set_active(phase='late search callback')
    with pytest.raises(TypeError):
        svc._finish_active('completed')
    svc._set_active(kind='search', phase='late search callback')
    assert svc.get_active('search')['phase'] == 'late search callback'
    assert svc.get_active('cleanup')['phase'] != 'late search callback'


# --- #7: corrupt state is quarantined, writes need an explicit ack --------
def test_corrupt_jobs_file_is_quarantined_and_write_blocked(tmp_path):
    path = tmp_path / 'jobs.json'
    path.write_text('{not json', encoding='utf-8')
    manager = JobManager(_Config(), None, str(path))
    assert manager.jobs == []
    corrupt = list(tmp_path.glob('jobs.json.*.corrupt'))
    assert corrupt and corrupt[0].read_text(encoding='utf-8') == '{not json'
    assert not path.exists()
    assert manager._persist() is False
    manager.acknowledge_corrupt_state()
    assert manager._persist() is True


def test_corrupt_config_file_is_quarantined_and_write_blocked(tmp_path):
    path = tmp_path / 'config.json'
    path.write_text('{not json', encoding='utf-8')
    cfg = ConfigManager(config_file=str(path))
    assert cfg.get_config()['quality'] == '320k'
    corrupt = list(tmp_path.glob('config.json.*.corrupt'))
    assert corrupt and corrupt[0].read_text(encoding='utf-8') == '{not json'
    assert not path.exists()
    assert cfg.save_config({'quality': 'flac'}) is False
    cfg.acknowledge_corrupt_state()
    assert cfg.save_config({'quality': 'flac'}) is True


def test_corrupt_failed_imports_state_is_quarantined(tmp_path):
    path = tmp_path / 'failed-imports-state.json'
    path.write_text('{not json', encoding='utf-8')
    recovery = FailedImportsRetry(_Config(), None, None, None, None,
                                  state_path=str(path))
    assert recovery._load_state() == {}
    corrupt = list(tmp_path.glob('failed-imports-state.json.*.corrupt'))
    assert corrupt and corrupt[0].read_text(encoding='utf-8') == '{not json'
    assert not path.exists()
    assert recovery._save_state({'x': 1}) is False
    recovery.acknowledge_corrupt_state()
    assert recovery._save_state({'x': 1}) is True


# --- #8: status snapshot must come from the run's own job id ---------------
def test_wanted_status_uses_run_job_progress_snapshot():
    snapshots = {
        'run-a': {'source': 'from-other-run', 'status': 'other'},
        'run-b': {'source': 'ytsearch3:mine', 'status': 'trying',
                  'candidate_index': 2, 'candidate_total': 3},
    }

    class Download:
        def get_download_progress(self, key=None):
            return dict(snapshots.get(key, {}))

    class Wanted:
        def get_active(self):
            return {'kind': 'cleanup', 'phase': 'running', 'run_job_id': 'run-b'}

        def get_actives(self):
            return {}

        def get_last_activity(self):
            return None

    class Stub:
        def __init__(self, *a, **k):
            pass

    app = Flask(__name__)
    register_routes(
        app=app, config_manager=_Config(), lidarr_client=Stub,
        download_manager=Download(), audio_converter=Stub(),
        source_manager=Stub(), auth_manager=Stub(), request_manager=Stub(),
        album_manager=Stub(), track_manager=Stub(), sources_api=Stub(),
        system_utils=Stub(), job_manager=None, wanted_search=Wanted())
    with app.test_client() as client:
        active = client.get('/api/wanted/status').get_json()['active']
    assert active['download_source'] == 'ytsearch3:mine'
    assert active['download_status'] == 'trying'
    assert active['download_candidate_current'] == 2


# --- #9: a contended retry returns busy and stays pending ------------------
def test_retry_on_contention_stays_pending(tmp_path, monkeypatch):
    manager = JobManager(_Config(), None, str(tmp_path / 'jobs.json'))
    job, _ = manager.enqueue('search', {'apply': False, 'source': 'wanted-ui'})
    manager.update_job(job['id'], next_attempt_at=0)
    svc = _svc(tmp_path, manager=manager)
    # Simulate another run claiming the slot between is_locked() and begin().
    monkeypatch.setattr(svc._coordinator, 'is_locked', lambda kind: False)
    monkeypatch.setattr(svc._coordinator, 'begin', lambda kind, **kw: None)
    svc._process_due_retries()
    claimed = manager.get_job(job['id'])
    assert claimed['status'] == 'pending'
    assert isinstance(claimed.get('next_attempt_at'), (int, float))
    assert claimed['next_attempt_at'] > time.time()
    searches = [j for j in manager.list_jobs(include_children=True)
                if j['kind'] == 'search']
    assert len(searches) == 1


# --- #10: duration tolerance comes from config -----------------------------
def test_duration_tolerance_uses_configured_deviation(tmp_path):
    class Config:
        def get_config(self):
            return {'max_duration_deviation': 0.20,
                    'max_duration_fallback_deviation': 0.25}

    recovery = FailedImportsRetry(Config(), None, None, None, None)
    tolerance = recovery._duration_tolerance()
    assert tolerance == 0.20
    assert recovery._duration_ok(1.15, 1000, tolerance) is True
    assert FailedImportsRetry._duration_ok(1.15, 1000) is False


# --- #11: credential posts must verify TLS ---------------------------------
@pytest.mark.parametrize('method,url_key,key_key', [
    ('authenticate_jellyfin', 'jellyfin_url', 'jellyfin_api_key'),
    ('authenticate_emby', 'emby_url', 'emby_api_key'),
])
def test_credential_posts_verify_tls(monkeypatch, method, url_key, key_key):
    import extend.auth_manager as auth_module

    captured = []

    class Response:
        status_code = 401
        text = 'denied'

    def fake_post(url, **kwargs):
        captured.append(kwargs)
        return Response()

    monkeypatch.setattr(auth_module.req, 'post', fake_post)

    class Config:
        def get_config(self):
            return {url_key: 'https://media.example', key_key: 'admin-key'}

    result = getattr(AuthManager(Config()), method)('user', 'pass')
    assert result['success'] is False
    assert 'verify' not in captured[0] or captured[0]['verify'] is not False


def test_credential_posts_honour_configured_ca_bundle(monkeypatch):
    import extend.auth_manager as auth_module

    captured = []

    class Response:
        status_code = 401
        text = 'denied'

    def fake_post(url, **kwargs):
        captured.append(kwargs)
        return Response()

    monkeypatch.setattr(auth_module.req, 'post', fake_post)

    class Config:
        def get_config(self):
            return {'jellyfin_url': 'https://media.example',
                    'jellyfin_api_key': 'admin-key',
                    'ca_bundle': '/etc/ssl/certs/internal.pem'}

    AuthManager(Config()).authenticate_jellyfin('user', 'pass')
    assert captured[0].get('verify') == '/etc/ssl/certs/internal.pem'
