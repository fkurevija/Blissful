#!/usr/bin/env python3
"""Re-encrypt stored YouTube cookies with a new Fernet key.

Run from the repository root (or pass the config path):

    python scripts/rotate_cookie_key.py /path/to/config.json

The new key is read from BLISSFUL_COOKIE_KEY_NEW when set, otherwise prompted
so it does not land in shell history. The old key remains only in the process
memory until the atomic key/config replacement succeeds; there is no backup
written automatically.
"""

from __future__ import annotations

import getpass
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from extend.config_manager import ConfigManager  # noqa: E402


def main() -> int:
    config_file = Path(sys.argv[1] if len(sys.argv) > 1 else "config.json")
    new_key = os.environ.get("BLISSFUL_COOKIE_KEY_NEW", "").strip()
    if not new_key:
        new_key = getpass.getpass("New Fernet cookie key: ").strip()
    cm = ConfigManager(str(config_file))
    if not cm.rotate_cookie_key(new_key):
        print("Cookie-key rotation was refused or failed; config/key unchanged.",
              file=sys.stderr)
        return 1
    print(f"Rotated YouTube cookie encryption key for {config_file}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
