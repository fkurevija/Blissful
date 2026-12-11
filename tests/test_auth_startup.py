"""Startup fail-closed behavior for BLISSFUL_REQUIRE_AUTH.

The guard lives at process startup, so a unit test that imports Blissful.py
would execute the whole application. Run the real entry point as a subprocess
with a temporary config directory and assert it refuses to start.
"""

import os
import subprocess
import sys
from pathlib import Path

import pytest

APP_DIR = Path(__file__).resolve().parents[1]


def test_require_auth_refuses_to_start_with_empty_token(tmp_path, monkeypatch):
    (tmp_path / "config.json").write_text('{"auth_token": ""}', encoding="utf-8")
    env = os.environ.copy()
    env.pop("BLISSFUL_AUTH_TOKEN", None)
    env.pop("SECRET_KEY", None)
    env.pop("FLASK_SECRET_KEY", None)
    env["BLISSFUL_REQUIRE_AUTH"] = "1"
    env["PYTHONDONTWRITEBYTECODE"] = "1"

    result = subprocess.run(
        [sys.executable, str(APP_DIR / "Blissful.py")],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
    )

    assert result.returncode == 1, result.stdout + result.stderr
    combined = (result.stdout + result.stderr).lower()
    assert "refusing to start an unauthenticated api" in combined


def test_require_auth_disabled_still_starts_with_empty_token(tmp_path, monkeypatch):
    """The guard is opt-in: without it, startup continues to the normal path."""
    (tmp_path / "config.json").write_text('{"auth_token": ""}', encoding="utf-8")
    env = os.environ.copy()
    env.pop("BLISSFUL_AUTH_TOKEN", None)
    env.pop("SECRET_KEY", None)
    env.pop("FLASK_SECRET_KEY", None)
    env["BLISSFUL_REQUIRE_AUTH"] = "0"
    env["PYTHONDONTWRITEBYTECODE"] = "1"

    # The second half of startup is environment/service-dependent; only assert
    # that the auth guard did not exit. A successful start may block on the
    # Flask server, so run briefly and inspect whether it reached startup.
    proc = subprocess.Popen(
        [sys.executable, str(APP_DIR / "Blissful.py")],
        cwd=tmp_path,
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        try:
            stdout, stderr = proc.communicate(timeout=10)
        except subprocess.TimeoutExpired:
            proc.terminate()
            stdout, stderr = proc.communicate()
        combined = (stdout + stderr).lower()
        assert "refusing to start an unauthenticated API" not in combined
        assert "starting flask application" in combined or "running on" in combined
    finally:
        if proc.poll() is None:
            proc.kill()