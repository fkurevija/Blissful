"""Redis login throttle wiring and lock behavior (fake Redis)."""

import math

import pytest

from extend.login_throttle import (
    LOCK_SECONDS,
    MAX_FAILURES,
    RedisLoginThrottle,
)
from extend.routes import _build_login_throttle


class _FakeScript:
    def __init__(self, fn):
        self.fn = fn
        self.calls = []

    def __call__(self, keys, args):
        self.calls.append((keys, args))
        return self.fn(keys, args)


class _FakeRedis:
    def __init__(self):
        self.hashes = {}
        self.scripts = {}

    def register_script(self, script):
        if script == RedisLoginThrottle.CHECK_SCRIPT:
            fn = self._check
        elif script == RedisLoginThrottle.FAIL_SCRIPT:
            fn = self._fail
        elif script == RedisLoginThrottle.RESET_SCRIPT:
            fn = self._reset
        else:
            raise AssertionError("unexpected Redis script")
        script_obj = _FakeScript(fn)
        self.scripts[script] = script_obj
        return script_obj

    def ping(self):
        return True

    def _hash(self, key):
        return self.hashes.setdefault(key, {})

    def _check(self, keys, args):
        key, now, max_failures = keys[0], float(args[0]), int(args[1])
        row = self._hash(key)
        failures = int(row.get("failures") or 0)
        locked = float(row.get("locked_until") or 0)
        if locked > now:
            return [0, math.ceil(locked - now)]
        if failures >= max_failures:
            self.hashes.pop(key, None)
            return [1, 0]
        return [1, 0]

    def _fail(self, keys, args):
        key, now, max_failures, lock_seconds = (
            keys[0], float(args[0]), int(args[1]), float(args[2])
        )
        row = self._hash(key)
        failures = int(row.get("failures") or 0) + 1
        first = float(row.get("first_failure") or 0) or now
        locked = now + lock_seconds if failures >= max_failures else 0
        row.update(failures=failures, first_failure=first,
                   locked_until=locked)
        return [failures, locked]

    def _reset(self, keys, args):
        self.hashes.pop(keys[0], None)
        return 1


def test_redis_throttle_locks_and_resets():
    client = _FakeRedis()
    throttle = RedisLoginThrottle("redis://127.0.0.1:6379/0", client=client)
    key = "203.0.113.9"

    assert throttle.check(key) == (True, 0)
    for _ in range(MAX_FAILURES):
        throttle.record_failure(key)

    allowed, retry_after = throttle.check(key)
    assert allowed is False
    assert retry_after > 0
    throttle.reset(key)
    assert throttle.check(key) == (True, 0)


def test_redis_backend_fails_closed_without_url(tmp_path, monkeypatch):
    monkeypatch.setenv("BLISSFUL_LOGIN_THROTTLE_BACKEND", "redis")
    monkeypatch.delenv("BLISSFUL_LOGIN_THROTTLE_REDIS_URL", raising=False)
    monkeypatch.delenv("REDIS_URL", raising=False)
    with pytest.raises(RuntimeError, match="requires"):
        _build_login_throttle(tmp_path / "config.json")
