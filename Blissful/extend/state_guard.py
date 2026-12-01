"""Quarantine corrupt JSON state instead of silently overwriting it.

Jobs, configuration and failed-import state are all persisted as JSON. A
corrupt file used to be logged and then silently replaced with defaults on
the next write, losing history. :class:`StateGuard` moves a corrupt file to a
timestamped ``.corrupt`` sibling and blocks writes until an operator calls
:meth:`StateGuard.acknowledge` -- explicit acknowledgement that the corrupt
copy has been inspected.
"""

import json
import logging
from copy import deepcopy
from datetime import datetime, timezone
from pathlib import Path

logger = logging.getLogger(__name__)


class StateGuard:
    """Tracks whether a state file is pending explicit acknowledgement."""

    def __init__(self):
        # Path to the quarantined ``.corrupt`` backup, or None when clean.
        self.pending = None

    # ------------------------------------------------------------------ load
    def load(self, path, default):
        """Read JSON state from *path*.

        Returns ``(value, quarantined_path_or_None)``. When the file exists
        but cannot be decoded it is moved to a timestamped ``.corrupt``
        sibling, *pending* is set, and ``deepcopy(default)`` is returned.
        """
        path = Path(path)
        if not path.exists():
            return deepcopy(default), None
        try:
            data = json.loads(path.read_text(encoding='utf-8'))
        except FileNotFoundError:
            # File vanished between exists() check and read — treat as missing,
            # not corrupt. Avoids false quarantine from TOCTOU races or mocks.
            return deepcopy(default), None
        except Exception as exc:
            stamp = datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%S%fZ')
            backup = path.with_name('%s.%s.corrupt' % (path.name, stamp))
            try:
                path.replace(backup)
                quarantined = str(backup)
            except OSError:
                quarantined = str(path)
            logger.error(
                'Corrupt state file %s quarantined at %s: %s',
                path, quarantined, exc)
            self.pending = quarantined
            return deepcopy(default), quarantined
        return data, None

    # ------------------------------------------------------------------ write gates
    def can_write(self):
        """False while a corrupt backup awaits explicit acknowledgement."""
        return self.pending is None

    def acknowledge(self):
        """Clear the pending corrupt backup (operator acknowledgement)."""
        prior = self.pending
        self.pending = None
        return prior
