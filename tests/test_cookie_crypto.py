"""YouTube cookies are encrypted at rest and decrypted in memory."""

import json
import os
import sys
from pathlib import Path

import pytest

APP_DIR = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(APP_DIR))

from extend.config_manager import ConfigManager  # noqa: E402
from extend.cookie_crypto import PREFIX, CookieBox  # noqa: E402


def test_cookie_box_roundtrip():
    from cryptography.fernet import Fernet
    box = CookieBox(Fernet.generate_key())
    value = 'cookie-value'
    encrypted = box.encrypt(value)
    assert encrypted.startswith(PREFIX)
    assert value not in encrypted
    assert box.decrypt(encrypted) == value
    assert box.encrypt(encrypted) == encrypted  # idempotent


def test_config_manager_encrypts_and_reloads(tmp_path):
    config_file = tmp_path / 'config.json'
    cm = ConfigManager(config_file=str(config_file))
    assert cm.save_config({'youtube_cookies': 'cookie-value'})
    disk = json.loads(config_file.read_text(encoding='utf-8'))
    assert disk['youtube_cookies'].startswith(PREFIX)
    assert 'cookie-value' not in config_file.read_text(encoding='utf-8')
    assert cm.get_config()['youtube_cookies'] == 'cookie-value'

    reloaded = ConfigManager(config_file=str(config_file))
    assert reloaded.get_config()['youtube_cookies'] == 'cookie-value'
    assert 'cookie-value' not in config_file.read_text(encoding='utf-8')
    if os.name != 'nt':
        assert (tmp_path / '.cookies.key').stat().st_mode & 0o077 == 0


def test_encrypted_value_without_key_is_cleared_not_rekeyed(tmp_path, monkeypatch):
    config_file = tmp_path / 'config.json'
    cm = ConfigManager(config_file=str(config_file))
    assert cm.save_config({'youtube_cookies': 'cookie-value'})
    key = tmp_path / '.cookies.key'
    assert key.exists()
    key.unlink()

    reloaded = ConfigManager(config_file=str(config_file))
    assert reloaded.get_config()['youtube_cookies'] == ''


def test_env_cookie_key_is_used(tmp_path, monkeypatch):
    from cryptography.fernet import Fernet
    key = Fernet.generate_key().decode('ascii')
    monkeypatch.setenv('BLISSFUL_COOKIE_KEY', key)
    config_file = tmp_path / 'config.json'
    cm = ConfigManager(config_file=str(config_file))
    assert cm.save_config({'youtube_cookies': 'cookie-value'})
    disk = json.loads(config_file.read_text(encoding='utf-8'))
    assert disk['youtube_cookies'].startswith(PREFIX)
    assert not (tmp_path / '.cookies.key').exists()
    reloaded = ConfigManager(config_file=str(config_file))
    assert reloaded.get_config()['youtube_cookies'] == 'cookie-value'


def test_invalid_env_cookie_key_fails_closed(tmp_path, monkeypatch):
    monkeypatch.setenv('BLISSFUL_COOKIE_KEY', 'not-a-key')
    config_file = tmp_path / 'config.json'
    config_file.write_text('{"youtube_cookies": "cookie-value"}', encoding='utf-8')
    with pytest.raises(ValueError):
        ConfigManager(config_file=str(config_file))
