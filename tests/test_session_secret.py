"""Session secrets must be stable across restarts/workers, not per-process."""

import os
import sys
from pathlib import Path

import pytest

APP_DIR = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(APP_DIR))

from flask import Flask  # noqa: E402

from extend.auth import install_auth  # noqa: E402
from extend.config_manager import ConfigManager  # noqa: E402


def _config(tmp_path):
    return ConfigManager(config_file=str(tmp_path / 'config.json'))


def test_install_auth_creates_stable_secret_file(tmp_path):
    cfg = _config(tmp_path)
    app = Flask(__name__)
    install_auth(app, cfg)
    secret = app.config['SECRET_KEY']
    assert isinstance(secret, str) and len(secret) >= 32
    secret_file = tmp_path / '.secret_key'
    assert secret_file.exists()
    assert secret_file.read_text(encoding='utf-8').strip() == secret
    if os.name != 'nt':
        assert secret_file.stat().st_mode & 0o077 == 0

    # A second app/worker using the same config directory must reuse it.
    app2 = Flask(__name__)
    install_auth(app2, cfg)
    assert app2.config['SECRET_KEY'] == secret
    config_file = tmp_path / 'config.json'
    if config_file.exists():
        assert secret not in config_file.read_text(encoding='utf-8')


def test_secret_key_environment_wins(tmp_path, monkeypatch):
    monkeypatch.setenv('SECRET_KEY', 'e' * 48)
    cfg = _config(tmp_path)
    app = Flask(__name__)
    install_auth(app, cfg)
    assert app.config['SECRET_KEY'] == 'e' * 48
    assert not (tmp_path / '.secret_key').exists()


@pytest.mark.skipif(os.name == 'nt', reason='chmod ACL semantics differ on Windows')
def test_secret_file_is_owner_only(tmp_path):
    cfg = _config(tmp_path)
    app = Flask(__name__)
    install_auth(app, cfg)
    mode = (tmp_path / '.secret_key').stat().st_mode & 0o777
    assert mode == 0o600
