"""At-rest encryption for YouTube cookies.

The config file contains credentials for a YouTube session. OS permissions
protect the file on a single host, but not backups, config exports, or a
mistaken commit. Fernet gives authenticated encryption with a key that is
stored separately (0600 key file or BLISSFUL_COOKIE_KEY).

This protects against disclosure of the config file alone. It is not a
replacement for OS permissions, disk encryption, or a real secret manager: a
process that can read both the config and its key can decrypt the cookies.
"""

from __future__ import annotations

import os
import tempfile
from pathlib import Path

from cryptography.fernet import Fernet, InvalidToken

PREFIX = "enc:v1:"


class CookieBox:
    def __init__(self, key: bytes):
        self._fernet = Fernet(key)

    @classmethod
    def load(cls, config_file: str | os.PathLike[str], *, has_value: bool,
             allow_generate: bool = True) -> "CookieBox | None":
        """Load/create a cookie key, or return None when no key is needed.

        An encrypted value without a key is never silently re-keyed: that would
        destroy the cookies. Callers should log and clear that value instead.
        """
        env_key = os.environ.get("BLISSFUL_COOKIE_KEY", "").strip()
        if env_key:
            try:
                return cls(env_key.encode("ascii"))
            except Exception as exc:  # invalid Fernet key
                raise ValueError(
                    "BLISSFUL_COOKIE_KEY is not a valid Fernet key"
                ) from exc

        key_path = Path(config_file).parent / ".cookies.key"
        if key_path.exists():
            key = key_path.read_bytes().strip()
            try:
                return cls(key)
            except Exception as exc:
                raise ValueError(f"Invalid cookie key at {key_path}") from exc

        if not has_value or not allow_generate:
            return None

        key = Fernet.generate_key()
        key_path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp_path = tempfile.mkstemp(
            prefix=".cookies.key.", suffix=".tmp",
            dir=str(key_path.parent),
        )
        try:
            with os.fdopen(fd, "wb") as f:
                f.write(key)
                f.flush()
                os.fsync(f.fileno())
            os.chmod(tmp_path, 0o600)
            os.replace(tmp_path, key_path)
            tmp_path = None
        finally:
            if tmp_path is not None:
                try:
                    os.unlink(tmp_path)
                except FileNotFoundError:
                    pass
        return cls(key)

    def encrypt(self, value: str) -> str:
        if not value:
            return value
        if value.startswith(PREFIX):
            return value
        return PREFIX + self._fernet.encrypt(value.encode("utf-8")).decode(
            "ascii"
        )

    def decrypt(self, value: str) -> str:
        if not value:
            return value
        if not value.startswith(PREFIX):
            return value
        try:
            return self._fernet.decrypt(value[len(PREFIX):].encode("ascii")).decode(
                "utf-8"
            )
        except InvalidToken as exc:
            raise ValueError("Cookie value could not be decrypted") from exc