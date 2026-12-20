"""
Shared helpers for the /media/Music library copy used as the
ManualImport workaround (Blissful issue #13 / BLISS-13).
"""

import logging
import shutil
from pathlib import Path

logger = logging.getLogger(__name__)

MUSIC_LIBRARY_ROOT = '/media/Music'


def music_library_path(artist, album, filename):
    """Return the library path for a track: /media/Music/<artist>/<album>/<filename>."""
    return Path(f'{MUSIC_LIBRARY_ROOT}/{artist}/{album}/{filename}')


def copy_to_music_library(source_path, artist, album, filename):
    """Copy source_path into the Music library.

    The file is placed at /media/Music/<artist>/<album>/<filename>, creating
    parent directories as needed; metadata is preserved via shutil.copy2.

    Returns the target Path on success, or None if the copy fails. A failed
    copy is non-fatal: callers treat the library rescan as the fallback path
    while Lidarr's ManualImport stays broken.
    """
    target = music_library_path(artist, album, filename)
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(str(source_path), str(target))
        logger.info('Copied %s to Music library: %s', source_path, target)
        return target
    except (FileNotFoundError, OSError) as exc:
        logger.warning(
            'Could not copy %s to Music library %s: %s', source_path, target, exc)
        return None
