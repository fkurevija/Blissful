"""Shared login-failure throttle.

The throttle must work when more than one worker/process serves requests. An
in-memory counter would become max_failures * workers (or never fire), so the
state lives in SQLite and is updated with an immediate transaction. The database
path is deliberately deployment-configurable: containers on one host can share a
volume, while a multi-host deployment needs an external store (Redis/Postgres)
or a single writer.

Policy: 10 failures per 15 minutes locks the key for 15 minutes. Successful
logins clear the key. The key is the client IP (or the first forwarded IP only
when the deployment explicitly trusts a proxy).
"""

from __future__ import annotations

import os
import sqlite3
import threading
import time
from pathlib import Path

from flask import request

MAX_FAILURES = 10
WINDOW_SECONDS = 15 * 60
LOCK_SECONDS = 15 * 60
RETENTION_SECONDS = 24 * 60 * 60


class LoginThrottle:
    def __init__(self, db_path: str | os.PathLike[str]):
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._init_lock = threading.Lock()
        self._init_db()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self.db_path), timeout=5.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA busy_timeout = 5000")
        return conn

    def _init_db(self) -> None:
        with self._init_lock:
            with self._connect() as conn:
                conn.execute("PRAGMA journal_mode = WAL")
                conn.execute(
                    """
                    CREATE TABLE IF NOT EXISTS login_attempts (
                        key TEXT PRIMARY KEY,
                        failures INTEGER NOT NULL DEFAULT 0,
                        first_failure REAL NOT NULL,
                        locked_until REAL NOT NULL DEFAULT 0
                    )
                    """
                )
                conn.execute(
                    "CREATE INDEX IF NOT EXISTS idx_login_attempts_first "
                    "ON login_attempts(first_failure)"
                )

    def client_key(self) -> str:
        # Kept as a helper so route code stays small and the trust decision is
        # explicit and testable.
        trust_proxy = os.environ.get("BLISSFUL_TRUST_PROXY", "").strip().lower() in (
            "1", "true", "yes", "on",
        )
        if trust_proxy:
            forwarded = request.headers.get("X-Forwarded-For", "")
            if forwarded:
                return forwarded.split(",", 1)[0].strip() or "unknown"
        return request.remote_addr or "unknown"

    def check(self, key: str) -> tuple[bool, int]:
        """Return ``(allowed, retry_after_seconds)`` for ``key``."""
        now = time.time()
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute(
                "SELECT failures, locked_until FROM login_attempts WHERE key = ?",
                (key,),
            ).fetchone()
            if row is None:
                return True, 0
            if row["locked_until"] > now:
                return False, int(row["locked_until"] - now) + 1
            if row["failures"] >= MAX_FAILURES:
                # Lock expired but the counter was not reset; allow one attempt
                # and clear the counter so the next failure starts a new window.
                conn.execute(
                    "UPDATE login_attempts SET failures = 0, first_failure = ?, "
                    "locked_until = 0 WHERE key = ?",
                    (now, key),
                )
                conn.commit()
                return True, 0
            conn.commit()
            return True, 0

    def record_failure(self, key: str) -> None:
        now = time.time()
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute(
                "SELECT failures, first_failure FROM login_attempts WHERE key = ?",
                (key,),
            ).fetchone()
            if row is None:
                failures = 1
                first_failure = now
            else:
                failures = int(row["failures"]) + 1
                first_failure = float(row["first_failure"]) or now
            locked_until = now + LOCK_SECONDS if failures >= MAX_FAILURES else 0.0
            conn.execute(
                """
                INSERT INTO login_attempts
                    (key, failures, first_failure, locked_until)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(key) DO UPDATE SET
                    failures = excluded.failures,
                    first_failure = excluded.first_failure,
                    locked_until = excluded.locked_until
                """,
                (key, failures, first_failure, locked_until),
            )
            conn.execute(
                "DELETE FROM login_attempts "
                "WHERE (locked_until < ? AND first_failure < ?) "
                "OR first_failure < ?",
                (now, now - RETENTION_SECONDS, now - RETENTION_SECONDS),
            )
            conn.commit()

    def reset(self, key: str) -> None:
        with self._connect() as conn:
            conn.execute("DELETE FROM login_attempts WHERE key = ?", (key,))
            conn.commit()