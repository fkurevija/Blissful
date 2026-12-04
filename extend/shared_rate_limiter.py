"""
Shared, cross-process rate limiter for network services.

Uses a JSON state file on a shared filesystem so multiple applications
running on the same host can coordinate request timing and avoid hammering
a common service (e.g. MusicBrainz, Discogs, AcoustID, iTunes, LrcLib).

The state file lives in a neutral, user-controlled location — not under
any music directory — so it works regardless of where your library is.

Design
------
- One JSON file maps service name -> last request timestamp (monotonic).
- ``acquire(service)`` blocks until ``min_interval`` seconds have elapsed
  since the last recorded request to that service (by any process), then
  records the current timestamp.
- ``fcntl.flock`` provides cross-process locking on Linux. On Windows or
  if locking is unavailable, falls back to independent in-process
  throttling (still protects a single process with multiple clients).
- ``record_backoff(service, seconds)`` pushes the next allowed request
  forward — call this on HTTP 429.

Usage
-----
    limiter = SharedRateLimiter()  # state at ~/.shared_rate_limits.json
    limiter.acquire('itunes.apple.com')   # blocks until slot available
    response = requests.get(...)          # make the request
    limiter.record_request('itunes.apple.com')  # record actual request time
    if response.status_code == 429:
        limiter.record_backoff('itunes.apple.com', 60)

Environment
-----------
SHARED_RATE_LIMITER_FILE      — state file path (default: ~/.shared_rate_limits.json)
SHARED_RATE_LIMIT_INTERVAL_<SERVICE>  — per-service min interval, e.g.
    SHARED_RATE_LIMIT_INTERVAL_ITUNES_APPLE_COM=2.0

Default intervals:
- musicbrainz.org:   1.1s  (≤1 req/sec)
- api.discogs.com:   1.0s  (≤60 req/min target)
- api.acoustid.org:  0.4s  (≤3 req/sec)
- itunes.apple.com:  1.0s
- lrclib.net:        1.0s
"""

from __future__ import annotations

import json
import logging
import os
import time
from pathlib import Path
from typing import Dict, Optional

logger = logging.getLogger(__name__)

# Default minimum interval between requests to each service (seconds).
DEFAULT_INTERVALS: Dict[str, float] = {
    'musicbrainz.org': 1.1,
    'api.discogs.com': 1.0,
    'api.acoustid.org': 0.4,
    'itunes.apple.com': 1.0,
    'lrclib.net': 1.0,
}

DEFAULT_STATE_FILE = os.environ.get(
    'SHARED_RATE_LIMITER_FILE',
    str(Path.home() / '.shared_rate_limits.json'),
)


def _service_key(service: str) -> str:
    return service.strip().lower()


def _env_interval(service: str, default: float) -> float:
    env_name = (
        'SHARED_RATE_LIMIT_INTERVAL_'
        + service.upper().replace('.', '_').replace('-', '_')
    )
    value = os.environ.get(env_name)
    if value and value.strip():
        try:
            return float(value.strip())
        except ValueError:
            logger.warning(
                'Invalid rate limit interval %r for %s, using %s',
                value,
                service,
                default,
            )
    return default


class SharedRateLimiter:
    """File-backed, cross-process rate limiter.

    Parameters
    ----------
    state_file:
        Path to the JSON state file. Parent directory is created if needed.
        Defaults to ``$SHARED_RATE_LIMITER_FILE`` or
        ``~/.shared_rate_limits.json``.
    service_intervals:
        Optional mapping of service name -> min interval seconds. Overrides
        defaults; env vars take precedence over both.
    """

    def __init__(
        self,
        state_file: Optional[str] = None,
        service_intervals: Optional[Dict[str, float]] = None,
    ):
        self.state_file = Path(state_file or DEFAULT_STATE_FILE)
        self.state_file.parent.mkdir(parents=True, exist_ok=True)
        self._intervals: Dict[str, float] = dict(DEFAULT_INTERVALS)
        if service_intervals:
            self._intervals.update(service_intervals)
        for service in list(self._intervals):
            self._intervals[service] = _env_interval(
                service, self._intervals[service]
            )
        self._in_process_fallback: Dict[str, float] = {}
        self._use_flock = self._flock_available()

    # ------------------------------------------------------------------
    # Locking
    # ------------------------------------------------------------------
    def _flock_available(self) -> bool:
        try:
            import fcntl  # noqa: F401
            return True
        except ImportError:
            return False

    def _read_state(self) -> Dict[str, float]:
        try:
            with open(self.state_file, 'r', encoding='utf-8') as fh:
                data = json.load(fh)
            if isinstance(data, dict):
                return {str(k): float(v) for k, v in data.items()}
        except (
            FileNotFoundError,
            json.JSONDecodeError,
            ValueError,
            TypeError,
            OSError,
        ):
            pass
        return {}

    def _write_state(self, state: Dict[str, float]) -> None:
        tmp = self.state_file.with_name(self.state_file.name + '.tmp')
        with open(tmp, 'w', encoding='utf-8') as fh:
            json.dump(state, fh)
        os.replace(tmp, self.state_file)

    def _reserve_slot_locked(self, key: str, interval: float) -> Optional[float]:
        """Atomically compute wait time and reserve a slot.

        Returns the number of seconds to wait before making the request,
        or ``None`` if a slot is available now (timestamp already written).
        """
        import fcntl

        fd = os.open(self.state_file, os.O_RDWR | os.O_CREAT, 0o644)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)  # type: ignore[attr-defined]
            try:
                state = self._read_state()
                now = time.monotonic()
                last = state.get(key, 0.0)
                wait = interval - (now - last)
                if wait <= 0:
                    state[key] = now
                    self._write_state(state)
                    return None
                # Reserve our slot so other processes see it and wait too.
                state[key] = now + wait
                self._write_state(state)
                return wait
            finally:
                fcntl.flock(fd, fcntl.LOCK_UN)  # type: ignore[attr-defined]
        finally:
            os.close(fd)

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------
    def interval_for(self, service: str) -> float:
        return self._intervals.get(_service_key(service), 1.0)

    def acquire(self, service: str) -> None:
        """Block until a request slot is available for ``service``.

        After this returns, the caller should make the request promptly
        and then call ``record_request(service)`` to record the actual
        request time (``acquire`` already reserves a slot, but recording
        the actual time keeps the state accurate if the request is slow).
        """
        key = _service_key(service)
        interval = self.interval_for(service)

        if self._use_flock:
            # Reserve a slot (possibly in the future) and sleep until it. Do NOT
            # re-reserve in a loop: writing a future timestamp and looping would
            # keep pushing it ahead, so the wait never elapses and this spins
            # forever. Single wait, matching the in-process fallback below.
            wait = self._reserve_slot_locked(key, interval)
            if wait is not None:
                time.sleep(wait)
            return
        else:
            now = time.monotonic()
            last = self._in_process_fallback.get(key, 0.0)
            wait = interval - (now - last)
            if wait > 0:
                time.sleep(wait)
                now = time.monotonic()
            self._in_process_fallback[key] = now

    def record_request(self, service: str) -> None:
        """Record that a request to ``service`` was just made.

        Call this after a successful request so the timestamp reflects
        the actual request time rather than the reserved slot time.
        """
        key = _service_key(service)
        now = time.monotonic()
        if self._use_flock:
            state = self._read_state()
            state[key] = max(state.get(key, 0.0), now)
            self._write_state(state)
        else:
            self._in_process_fallback[key] = now

    def record_backoff(self, service: str, seconds: float) -> None:
        """Push the next allowed request for ``service`` forward.

        Call this when the service returns HTTP 429.
        """
        key = _service_key(service)
        next_ts = time.monotonic() + seconds
        if self._use_flock:
            state = self._read_state()
            state[key] = max(state.get(key, 0.0), next_ts)
            self._write_state(state)
        else:
            self._in_process_fallback[key] = max(
                self._in_process_fallback.get(key, 0.0), next_ts
            )

    def next_available_at(self, service: str) -> float:
        """Return the monotonic time when the next request is allowed."""
        key = _service_key(service)
        interval = self.interval_for(service)
        if self._use_flock:
            state = self._read_state()
        else:
            state = dict(self._in_process_fallback)
        last = state.get(key, 0.0)
        return last + interval


# Module-level singleton for convenience; clients create their own instances.
limiter = SharedRateLimiter()
