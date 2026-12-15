"""The fresh-image default Trackseerr URL must match the Compose service name.

The service is reachable as ``trackseerr`` inside the Docker network; the
previous ``trackseer`` typo made a brand-new install point at a host that does
not exist. These guards keep the Python default, the JS form default, and the
HTML placeholder from drifting apart again.
"""

from pathlib import Path

from extend.config_manager import ConfigManager
from extend.trackseer_client import create_trackseer_client

APP_DIR = Path(__file__).resolve().parents[1]
EXPECTED_URL = 'http://trackseerr:5250'


def _config_manager(tmp_path, monkeypatch):
    # A missing config file exercises the built-in defaults; clear the env
    # fallback so the assertion is about the default, not the shell.
    monkeypatch.delenv('TRACKSEER_URL', raising=False)
    return ConfigManager(config_file=str(tmp_path / 'missing-config.json'))


def test_default_config_uses_trackseerr_service_name(tmp_path, monkeypatch):
    cm = _config_manager(tmp_path, monkeypatch)
    assert cm.get_config()['trackseer_url'] == EXPECTED_URL


def test_trackseer_client_falls_back_to_trackseerr_service_name(tmp_path, monkeypatch):
    cm = _config_manager(tmp_path, monkeypatch)
    client = create_trackseer_client(config_manager=cm)
    assert client.url == EXPECTED_URL


def test_lidarr_tab_placeholder_uses_trackseerr_service_name():
    html = (APP_DIR / 'templates/tabs/library-manager_tab.html').read_text(encoding='utf-8')
    assert f'placeholder="{EXPECTED_URL}"' in html
    # The typo must not linger anywhere in the library tab.
    assert 'http://trackseer:5250' not in html


def test_config_js_default_uses_trackseerr_service_name():
    js = (APP_DIR / 'static/js/config.js').read_text(encoding='utf-8')
    field_line = next(
        line for line in js.splitlines()
        if "key: 'trackseer_url'" in line and 'default:' in line
    )
    assert f"default: '{EXPECTED_URL}'" in field_line