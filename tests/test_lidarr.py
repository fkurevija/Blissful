"""Tests for the Lidarr download-queue skip in /api/download-album.

Covers: queue match by albumId, fuzzy match by artist+title, status
filtering (active vs non-active), fail-open on queue errors, and
skip when album_id / request_client is absent.
"""

import sys
from pathlib import Path

import pytest
from flask import Flask

APP_DIR = Path(__file__).resolve().parents[1]
if str(APP_DIR) not in sys.path:
    sys.path.insert(0, str(APP_DIR))

from extend.routes import register_routes  # noqa: E402
from extend.job_manager import JobManager  # noqa: E402


class Config:
    def get_setting(self, key, default=None):
        return default


class Stub:
    """Minimal stand-in manager: no-op methods, safe defaults."""

    def __init__(self, *args, **kwargs):
        pass

    def __getattr__(self, name):
        def _noop(*a, **k):
            return None
        return _noop


class QueueStub:
    """Controllable Lidarr client for queue-check tests."""

    def __init__(self, records=None, raise_on_queue=False):
        self.records = records or []
        self.raise_on_queue = raise_on_queue
        self.calls = 0

    def get_all_queue_records(self):
        self.calls += 1
        if self.raise_on_queue:
            raise RuntimeError('Lidarr queue offline')
        return self.records


class Albums:
    def __init__(self, album_tracks=None, raise_lookup=False):
        self.album_tracks = album_tracks or []
        self.raise_lookup = raise_lookup

    def get_album_tracks(self, album_id):
        if self.raise_lookup:
            raise RuntimeError('Lidarr offline')
        return {'success': True, 'tracks': self.album_tracks}


def _app(tmp_path, jobs, queue_stub=None, album_tracks=None,
         raise_lookup=False, request_client=None):
    app = Flask(__name__)
    register_routes(
        app=app, config_manager=Config(), lidarr_client=queue_stub or Stub(),
        download_manager=Stub(), audio_converter=Stub(),
        source_manager=Stub(), auth_manager=Stub(), request_manager=Stub(),
        album_manager=Albums(album_tracks, raise_lookup),
        track_manager=Stub(), sources_api=Stub(),
        system_utils=Stub(), job_manager=jobs, wanted_search=None,
        request_client=request_client,
    )
    return app


def _payload(tracks, album_id=42, artist='Metallica', album='Metallica'):
    return {'artist': artist, 'album': album, 'album_id': album_id,
            'tracks': tracks}


# ------------------------------------------------------------------ skip cases


def test_download_album_skipped_when_album_in_queue_by_album_id(tmp_path, jobs):
    queue_stub = QueueStub(records=[{
        'albumId': 42, 'artist': 'Metallica', 'title': 'Metallica',
        'status': 'downloading',
    }])
    app = _app(tmp_path, jobs, queue_stub=queue_stub)
    with app.test_client() as client:
        response = client.post(
            '/api/download-album', json=_payload([{'title': 'Enter Sandman'}]))

    assert response.status_code == 200
    data = response.get_json()
    assert data['queued'] is False
    assert data['tracks_queued'] == 0
    assert data['skipped_existing'] == 1
    assert 'already in Lidarr download queue' in data['message']
    assert not jobs.list_jobs()


def test_download_album_skipped_when_artist_and_title_match(tmp_path, jobs):
    queue_stub = QueueStub(records=[{
        'artist': '  METALLICA  ', 'title': '  metallica  ',
        'status': 'importing',
    }])
    app = _app(tmp_path, jobs, queue_stub=queue_stub)
    with app.test_client() as client:
        response = client.post(
            '/api/download-album', json=_payload([{'title': 'Enter Sandman'}]))

    assert response.status_code == 200
    data = response.get_json()
    assert data['queued'] is False
    assert data['tracks_queued'] == 0
    assert not jobs.list_jobs()


def test_download_album_not_skipped_on_ambiguous_artist_title_collision(tmp_path, jobs):
    """Two queue entries share artist+title: refuse to skip the wrong album."""
    queue_stub = QueueStub(records=[
        {'albumId': 41, 'artist': 'Metallica', 'title': 'Metallica', 'status': 'downloading'},
        {'albumId': 42, 'artist': 'Metallica', 'title': 'Metallica', 'status': 'queued'},
    ])
    app = _app(tmp_path, jobs, queue_stub=queue_stub)
    with app.test_client() as client:
        response = client.post(
            '/api/download-album',
            json=_payload([{'title': 'Enter Sandman'}], album_id=99))
    assert response.status_code == 202
    data = response.get_json()
    assert data['tracks_queued'] == 1
    job = jobs.get_job(data['job']['id'])
    assert job is not None


def test_download_album_not_skipped_when_fuzzy_album_id_disagrees(tmp_path, jobs):
    """Single fuzzy match whose albumId disagrees: do not skip the wrong album."""
    queue_stub = QueueStub(records=[
        {'albumId': 41, 'artist': 'Metallica', 'title': 'Metallica', 'status': 'downloading'},
    ])
    app = _app(tmp_path, jobs, queue_stub=queue_stub)
    with app.test_client() as client:
        response = client.post(
            '/api/download-album',
            json=_payload([{'title': 'Enter Sandman'}], album_id=99))
    assert response.status_code == 202
    data = response.get_json()
    assert data['tracks_queued'] == 1


# ------------------------------------------------------------- not-skipped cases


def test_download_album_not_skipped_for_non_active_status(tmp_path, jobs):
    queue_stub = QueueStub(records=[{
        'albumId': 42, 'artist': 'Metallica', 'title': 'Metallica',
        'status': 'completed',
    }])
    app = _app(tmp_path, jobs, queue_stub=queue_stub)
    with app.test_client() as client:
        response = client.post(
            '/api/download-album', json=_payload([{'title': 'Enter Sandman'}]))

    assert response.status_code == 202
    data = response.get_json()
    assert data['tracks_queued'] == 1
    job = jobs.get_job(data['job']['id'])
    assert job is not None


def test_download_album_not_skipped_for_other_album(tmp_path, jobs):
    queue_stub = QueueStub(records=[{
        'albumId': 99, 'artist': 'Other Artist', 'title': 'Other Album',
        'status': 'downloading',
    }])
    app = _app(tmp_path, jobs, queue_stub=queue_stub)
    with app.test_client() as client:
        response = client.post(
            '/api/download-album', json=_payload([{'title': 'Enter Sandman'}]))

    assert response.status_code == 202
    data = response.get_json()
    assert data['tracks_queued'] == 1
    job = jobs.get_job(data['job']['id'])
    assert job is not None


# ------------------------------------------------------------------ fail-open


def test_download_album_fail_open_on_queue_error(tmp_path, jobs):
    queue_stub = QueueStub(raise_on_queue=True)
    app = _app(tmp_path, jobs, queue_stub=queue_stub)
    with app.test_client() as client:
        response = client.post(
            '/api/download-album', json=_payload([{'title': 'Enter Sandman'}]))

    assert response.status_code == 202
    data = response.get_json()
    assert data['tracks_queued'] == 1
    job = jobs.get_job(data['job']['id'])
    assert job is not None


def test_download_album_fail_open_on_non_list_queue(tmp_path, jobs):
    class BadStub:
        def get_all_queue_records(self):
            return {'records': []}  # dict, not list

    app = _app(tmp_path, jobs, queue_stub=BadStub())
    with app.test_client() as client:
        response = client.post(
            '/api/download-album', json=_payload([{'title': 'Enter Sandman'}]))

    assert response.status_code == 202
    data = response.get_json()
    assert data['tracks_queued'] == 1


# ------------------------------------------------------------------ edge cases


def test_download_album_queue_check_skipped_without_album_id(tmp_path, jobs):
    queue_stub = QueueStub(records=[{
        'albumId': 42, 'artist': 'Metallica', 'title': 'Metallica',
        'status': 'downloading',
    }])
    app = _app(tmp_path, jobs, queue_stub=queue_stub)
    with app.test_client() as client:
        body = _payload([{'title': 'Enter Sandman'}])
        body.pop('album_id')
        response = client.post('/api/download-album', json=body)

    assert response.status_code == 202
    data = response.get_json()
    assert data['tracks_queued'] == 1


def test_download_album_queue_check_skipped_without_request_client(tmp_path, jobs):
    app = _app(tmp_path, jobs, request_client=None)
    with app.test_client() as client:
        response = client.post(
            '/api/download-album', json=_payload([{'title': 'Enter Sandman'}]))

    assert response.status_code == 202


# ------------------------------------------------------------------ pre-import check (job processing)

def test_job_processing_skips_import_when_lidarr_already_has_files(tmp_path):
    """Blissful must not rescan/import into Lidarr when all tracks already
    haveFile=true — Lidarr's own torrent may have finished while Blissful
    was downloading the same album."""
    from unittest.mock import Mock

    lidarr_client = Mock()
    lidarr_client.get_album_tracks.return_value = [
        {'hasFile': True}, {'hasFile': True}
    ]

    wanted_search = Mock()
    wanted_search._get_client.return_value = lidarr_client

    album_manager = Mock()
    album_manager.download_album.return_value = {
        'success': True, 'completed_tracks': 2, 'total_tracks': 2,
        'successful': 2, 'failed': 0, 'rounds': 1,
    }

    config = Mock()
    config.get_setting.return_value = None
    jm = JobManager(config, album_manager,
                    storage_path=str(tmp_path / 'jobs.json'),
                    wanted_search=wanted_search)

    job = {
        'id': 'test-job-skip',
        'kind': 'album',
        'status': 'pending',
        'payload': {
            'artist': 'Test Artist', 'album': 'Test Album',
            'album_id': 42,
            'tracks': [{'title': 'Track 1'}, {'title': 'Track 2'}],
            'target_path': '',
        },
        'progress_total': 2,
    }
    jm.jobs = [job]
    jm._process(job)

    lidarr_client.rescan_album.assert_not_called()
    lidarr_client.manual_import_album.assert_not_called()


def test_job_processing_imports_when_lidarr_missing_files(tmp_path):
    """When not all tracks haveFile, Blissful should still trigger
    Lidarr rescan + manual import."""
    from unittest.mock import Mock
    from unittest.mock import patch

    lidarr_client = Mock()
    lidarr_client.get_album_tracks.return_value = [
        {'hasFile': True}, {'hasFile': False},
    ]
    lidarr_client.rescan_album.return_value = True
    lidarr_client.manual_import_album.return_value = True

    wanted_search = Mock()
    wanted_search._get_client.return_value = lidarr_client

    album_manager = Mock()
    album_manager.download_album.return_value = {
        'success': True, 'completed_tracks': 2, 'total_tracks': 2,
        'successful': 2, 'failed': 0, 'rounds': 1,
    }

    config = Mock()
    config.get_setting.return_value = None
    jm = JobManager(config, album_manager,
                    storage_path=str(tmp_path / 'jobs.json'),
                    wanted_search=wanted_search)

    job = {
        'id': 'test-job-import',
        'kind': 'album',
        'status': 'pending',
        'payload': {
            'artist': 'Test Artist', 'album': 'Test Album',
            'album_id': 42,
            'tracks': [{'title': 'Track 1'}, {'title': 'Track 2'}],
            'target_path': '',
        },
        'progress_total': 2,
    }
    jm.jobs = [job]

    with patch('extend.job_manager.time.sleep'):
        jm._process(job)

    lidarr_client.rescan_album.assert_called_once_with(42)
    lidarr_client.manual_import_album.assert_called_once()


def test_job_processing_pre_check_error_fails_open_to_import(tmp_path):
    """If the pre-import get_album_tracks check errors, Blissful still
    triggers rescan + manual import (fail-open) rather than silently
    skipping the import."""
    from unittest.mock import Mock
    from unittest.mock import patch

    lidarr_client = Mock()
    lidarr_client.get_album_tracks.side_effect = [
        RuntimeError('Lidarr offline'),   # pre-check fails -> fail-open
        [{'hasFile': True}, {'hasFile': False}],  # post-import verify
    ]
    lidarr_client.rescan_album.return_value = True
    lidarr_client.manual_import_album.return_value = True

    wanted_search = Mock()
    wanted_search._get_client.return_value = lidarr_client

    album_manager = Mock()
    album_manager.download_album.return_value = {
        'success': True, 'completed_tracks': 2, 'total_tracks': 2,
        'successful': 2, 'failed': 0, 'rounds': 1,
    }

    config = Mock()
    config.get_setting.return_value = None
    jm = JobManager(config, album_manager,
                    storage_path=str(tmp_path / 'jobs.json'),
                    wanted_search=wanted_search)

    job = {
        'id': 'test-job-fail-open',
        'kind': 'album',
        'status': 'pending',
        'payload': {
            'artist': 'Test Artist', 'album': 'Test Album',
            'album_id': 42,
            'tracks': [{'title': 'Track 1'}, {'title': 'Track 2'}],
            'target_path': '',
        },
        'progress_total': 2,
    }
    jm.jobs = [job]

    with patch('extend.job_manager.time.sleep'):
        jm._process(job)

    lidarr_client.rescan_album.assert_called_once_with(42)
    lidarr_client.manual_import_album.assert_called_once()
