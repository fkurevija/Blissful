"""Manual album downloads must backfill missing tracks only (not the whole album)."""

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
    def __init__(self, *args, **kwargs):
        pass

    def get_all_queue_records(self):
        return []

    def __getattr__(self, name):
        def _noop(*a, **k):
            return None
        return _noop


def _app(tmp_path, jobs, album_tracks=None, raise_lookup=False):
    class Albums:
        def get_album_tracks(self, album_id):
            if raise_lookup:
                raise RuntimeError('Lidarr offline')
            return {'success': True, 'tracks': album_tracks or []}

    app = Flask(__name__)
    register_routes(
        app=app, config_manager=Config(), lidarr_client=Stub(),
        download_manager=Stub(), audio_converter=Stub(),
        source_manager=Stub(), auth_manager=Stub(), request_manager=Stub(),
        album_manager=Albums(), track_manager=Stub(),
        sources_api=Stub(), system_utils=Stub(), job_manager=jobs,
        wanted_search=None,
    )
    return app


def _payload(tracks):
    return {'artist': 'Metallica', 'album': 'Metallica', 'album_id': 42,
            'tracks': tracks}


def _lidarr_tracks():
    return [
        {'id': 1, 'title': 'Enter Sandman', 'trackNumber': 1, 'hasFile': True},
        {'id': 2, 'title': 'Sad but True', 'trackNumber': 2, 'hasFile': False},
        {'id': 3, 'title': 'The Unforgiven', 'trackNumber': 3, 'hasFile': False},
        {'id': 4, 'title': 'Nothing Else Matters', 'trackNumber': 4, 'hasFile': True},
    ]


def test_manual_album_download_queues_only_missing_tracks(tmp_path, jobs):
    posted = [
        {'title': 'Enter Sandman', 'trackNumber': 1, 'id': 1},
        {'title': 'Sad but True', 'trackNumber': 2, 'id': 2},
        {'title': 'The Unforgiven', 'trackNumber': 3, 'id': 3},
        {'title': 'Nothing Else Matters', 'trackNumber': 4, 'id': 4},
    ]
    app = _app(tmp_path, jobs, album_tracks=_lidarr_tracks())
    with app.test_client() as client:
        response = client.post('/api/download-album', json=_payload(posted))
    assert response.status_code == 202
    data = response.get_json()
    assert data['tracks_queued'] == 2
    assert data['skipped_existing'] == 2
    job = jobs.get_job(data['job']['id'])
    titles = [t['title'] for t in job['payload']['tracks']]
    assert titles == ['Sad but True', 'The Unforgiven']
    assert job['payload']['skipped_existing'] == 2


def test_manual_album_download_skips_existing_by_title_when_no_id(tmp_path, jobs):
    posted = [
        {'title': ' enter SANDMAN '},
        {'title': 'Sad but True'},
        {'title': 'Unknown Deep Cut'},
    ]
    app = _app(tmp_path, jobs, album_tracks=_lidarr_tracks())
    with app.test_client() as client:
        response = client.post('/api/download-album', json=_payload(posted))
    data = response.get_json()
    assert response.status_code == 202
    assert data['skipped_existing'] == 1
    assert [t['title'] for t in jobs.get_job(data['job']['id'])['payload']['tracks']] == [
        'Sad but True', 'Unknown Deep Cut']


def test_manual_album_download_keeps_tracks_when_lidarr_lookup_fails(tmp_path, jobs):
    posted = [{'title': 'Enter Sandman'}, {'title': 'Sad but True'}]
    app = _app(tmp_path, jobs, raise_lookup=True)
    with app.test_client() as client:
        response = client.post('/api/download-album', json=_payload(posted))
    assert response.status_code == 202
    assert response.get_json()['skipped_existing'] == 0
    assert len(jobs.get_job(response.get_json()['job']['id'])['payload']['tracks']) == 2


def test_manual_album_download_with_no_missing_tracks_queues_nothing(tmp_path, jobs):
    posted = [{'title': 'Enter Sandman', 'id': 1},
              {'title': 'Nothing Else Matters', 'id': 4}]
    app = _app(tmp_path, jobs, album_tracks=_lidarr_tracks())
    with app.test_client() as client:
        response = client.post('/api/download-album', json=_payload(posted))
    assert response.status_code == 200
    assert response.get_json()['queued'] is False
    assert response.get_json()['tracks_queued'] == 0
    assert not jobs.list_jobs()


def test_manual_album_download_without_album_id_keeps_explicit_track_list(tmp_path, jobs):
    posted = [{'title': 'Enter Sandman'}, {'title': 'Sad but True'}]
    app = _app(tmp_path, jobs, album_tracks=_lidarr_tracks())
    body = _payload(posted)
    body.pop('album_id')
    with app.test_client() as client:
        response = client.post('/api/download-album', json=body)
    assert response.status_code == 202
    assert response.get_json()['skipped_existing'] == 0
    assert len(jobs.get_job(response.get_json()['job']['id'])['payload']['tracks']) == 2
