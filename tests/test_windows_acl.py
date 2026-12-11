"""Windows ACL verification for config writes (S-18)."""

import os
import subprocess
import sys
from pathlib import Path

import pytest

APP_DIR = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(APP_DIR))

from flask import Flask  # noqa: E402

from extend.auth import install_auth  # noqa: E402
from extend.config_manager import ConfigManager  # noqa: E402

TOKEN = 'acl-token-' + 'x' * 40


def _assert_no_world_or_authenticated_reads(path):
    result = subprocess.run(
        ['icacls', str(path)],
        check=True, capture_output=True, text=True,
    )
    acl = result.stdout
    # Administrators/SYSTEM retain normal administrative access; the point is
    # that ordinary users/Everyone must not inherit read access to secrets.
    assert 'BUILTIN\\Users' not in acl
    assert 'Everyone' not in acl
    assert 'AUTHENTICATED_USERS' not in acl


@pytest.mark.skipif(os.name != 'nt', reason='Windows ACL check only')
def test_windows_config_file_has_no_world_or_users_read(tmp_path):
    config_file = tmp_path / 'config.json'
    cm = ConfigManager(config_file=str(config_file))
    assert cm.save_config({'auth_token': TOKEN})
    assert config_file.exists()
    _assert_no_world_or_authenticated_reads(config_file)


@pytest.mark.skipif(os.name != 'nt', reason='Windows ACL check only')
def test_windows_secret_and_cookie_keys_are_not_world_readable(tmp_path):
    config_file = tmp_path / 'config.json'
    config_file.write_text('{"youtube_cookies": "cookie-value"}',
                           encoding='utf-8')
    cm = ConfigManager(str(config_file))
    # ConfigManager migrates plaintext cookies and writes a 0600 key.
    assert (tmp_path / '.cookies.key').exists()

    app = Flask(__name__)
    install_auth(app, cm)
    assert (tmp_path / '.secret_key').exists()

    _assert_no_world_or_authenticated_reads(tmp_path / '.secret_key')
    _assert_no_world_or_authenticated_reads(tmp_path / '.cookies.key')
