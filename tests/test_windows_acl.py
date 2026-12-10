"""Windows ACL verification for config writes (S-18)."""

import os
import subprocess
import sys
from pathlib import Path

import pytest

APP_DIR = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(APP_DIR))

from extend.config_manager import ConfigManager  # noqa: E402

TOKEN = 'acl-token-' + 'x' * 40


@pytest.mark.skipif(os.name != 'nt', reason='Windows ACL check only')
def test_windows_config_file_has_no_world_or_users_read(tmp_path):
    config_file = tmp_path / 'config.json'
    cm = ConfigManager(config_file=str(config_file))
    assert cm.save_config({'auth_token': TOKEN})
    assert config_file.exists()

    result = subprocess.run(
        ['icacls', str(config_file)],
        check=True, capture_output=True, text=True,
    )
    acl = result.stdout
    # Administrators/SYSTEM retain normal administrative access; the point is
    # that ordinary users/Everyone must not inherit read access to secrets.
    assert 'BUILTIN\\Users' not in acl
    assert 'Everyone' not in acl
    assert 'AUTHENTICATED_USERS' not in acl
