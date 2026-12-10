"""Allowed roots for download/library writes.

The allowlist is a security control: a client-supplied target path must resolve
under one of these roots before a move or write happens. Defaults are the
container paths used by the bundled Compose deployment; deployments can add
their own roots through config or the environment.
"""

import json
import os
import posixpath
from collections.abc import Sequence

DEFAULT_ALLOWED_TARGET_ROOTS = ('/downloads', '/media/Music')


def parse_allowed_roots(
    value: str | Sequence[str] | None,
    default: Sequence[str] = DEFAULT_ALLOWED_TARGET_ROOTS,
) -> list[str]:
    """Return a validated, de-duplicated list of absolute target roots.

    Accepts a list/tuple from config, a JSON array string, or a newline-separated
    string (the latter is convenient for env/UI input). Raises ``ValueError``
    for empty input, relative paths, non-strings, or the filesystem root.
    """
    if value is None:
        return list(default)

    if isinstance(value, str):
        text = value.strip()
        if not text:
            raise ValueError('must contain at least one path')
        try:
            parsed = json.loads(text)
        except json.JSONDecodeError:
            parsed = [line.strip() for line in text.splitlines() if line.strip()]
    else:
        parsed = value

    if not isinstance(parsed, (list, tuple)) or not parsed:
        raise ValueError('must be a non-empty array of paths')

    roots: list[str] = []
    for item in parsed:
        if not isinstance(item, str) or not item.strip():
            raise ValueError('each root must be a non-empty string')
        candidate = item.strip()
        # Container paths such as /downloads should stay POSIX-style even on
        # Windows tests; Windows drive paths use the native normaliser.
        if candidate.startswith('/') and not os.path.splitdrive(candidate)[0]:
            root = posixpath.normpath(candidate)
        else:
            root = os.path.normpath(candidate)
        if root in ('/', '//', '\\', os.path.sep) or root.strip('/\\') == '':
            raise ValueError('the filesystem root is not allowed')
        drive, tail = os.path.splitdrive(root)
        if drive and tail in ('', os.path.sep, '\\'):
            raise ValueError('a drive root is not allowed')
        if not (os.path.isabs(root) or root.startswith('/')):
            raise ValueError(f'not an absolute path: {item!r}')
        if root not in roots:
            roots.append(root)
    return roots
