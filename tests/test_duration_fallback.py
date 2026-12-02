"""Tests for the two-pass duration fallback and its configurable tolerance."""

import sys
from pathlib import Path

APP_DIR = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(APP_DIR))

from extend.config_manager import ConfigManager  # noqa: E402
from extend.download_manager import DownloadManager  # noqa: E402


def make_manager(tmp_path, primary=0.20, fallback=0.25):
    config = {
        'max_duration_deviation': primary,
        'max_duration_fallback_deviation': fallback,
        'acoustid_verify_enabled': False,
    }
    manager = DownloadManager(download_dir=str(tmp_path / 'downloads'),
                              config_manager=config)
    manager.reset_download_progress()
    return manager


def stub_sources(manager, tmp_path, durations):
    """Return fake yt-dlp results whose files live under tmp_path."""
    results = []

    def fake(source, artist, title, expected_duration=None):
        path = tmp_path / f'candidate-{len(results)}.mp3'
        path.write_text('fake audio', encoding='utf-8')
        results.append(path)
        return {
            'success': True,
            'file_path': str(path),
            'duration': durations[(len(results) - 1) % len(durations)],
            'thumbnail_path': None,
        }

    manager._download_from_source = fake
    return results


def test_default_tolerances_are_0_20_and_0_25():
    cfg = ConfigManager(
        config_file=str(Path(__file__).parent / 'missing-config.json')
    ).get_config()
    assert cfg['max_duration_deviation'] == 0.20
    assert cfg['max_duration_fallback_deviation'] == 0.25


def test_fallback_tolerance_is_never_tighter_than_primary(tmp_path):
    manager = make_manager(tmp_path, primary=0.30, fallback=0.10)
    assert manager._duration_fallback_tolerance(0.30) == 0.30


def test_duration_fallback_accepts_closest_candidate(tmp_path):
    manager = make_manager(tmp_path)
    paths = stub_sources(manager, tmp_path, [125, 121])

    result = manager.download_track('Artist', 'Title', expected_duration=100)

    assert result['success'] is True
    assert result['duration'] == 121
    assert Path(result['file_path']) == paths[1]
    assert paths[1].is_file()
    assert not paths[0].exists(), 'other rejected candidates are deleted'

    progress = manager.get_download_progress()
    assert progress['status'] == 'downloaded'
    assert any(a['status'] == 'accepted-fallback'
               for a in progress['attempts'])


def test_fallback_can_be_disabled_by_matching_primary(tmp_path):
    manager = make_manager(tmp_path, primary=0.20, fallback=0.20)
    paths = stub_sources(manager, tmp_path, [125, 121])

    result = manager.download_track('Artist', 'Title', expected_duration=100)

    assert result['success'] is False
    assert result['error'] == 'Duration mismatch'
    assert not paths[0].exists()
    assert not paths[1].exists()
