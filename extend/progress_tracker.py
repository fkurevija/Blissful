"""Progress tracking for wanted search and stale cleanup runs."""

import logging

logger = logging.getLogger(__name__)


def _set_active(self, kind, **updates):
    """Update this service's run-scoped active state for ``kind``."""
    return self._coordinator.update(kind, **updates)


def _finish_active(self, status, kind):
    """Mark the active run for ``kind`` as finished with ``status``."""
    return self._coordinator.finish(kind, status)


def _busy_report(self):
    """Report that a run is already in progress."""
    return {
        'success': False,
        'already_running': True,
        'error': 'A wanted search or cleanup is already running',
        'active': self.get_active(),
    }


def _aggregate_progress_callback(service, job_progress, index, total_albums,
                                 total_tracks, artist, album_title,
                                 kind='cleanup'):
    """Build a per-album progress callback that never shrinks the grand total.

    ``service`` is the :class:`WantedSearchService` instance owning the run.
    The returned ``(progress, state)`` tuple mirrors the historic signature so
    existing callers and tests keep working unchanged.
    """
    state = {'by_album': {}}

    def progress(phase, **details):
        key = (
            str(details.get('album_id') or details.get('album_title') or album_title or ''),
            str(details.get('artist') or artist or ''),
        )
        completed = int(
            details.get('download_download_index')
            or details.get('download_index')
            or details.get('completed_tracks')
            or details.get('verified')
            or 0
        )
        state['by_album'][key] = max(state['by_album'].get(key, 0), completed)
        current = sum(state['by_album'].values())
        payload = {
            'phase': phase,
            'artist': details.get('artist') or artist,
            'album_title': details.get('album_title') or album_title,
            'album_index': index,
            'total_albums': total_albums,
            'current_track': current,
            'completed_tracks': current,
            'total_tracks': total_tracks,
        }
        payload.update(details)
        # The run-level aggregate is the source of truth for the toast and
        # Details bar: one child album can't reset or shrink the total.
        payload['current_track'] = current
        payload['completed_tracks'] = current
        payload['total_tracks'] = total_tracks

        service._set_active(kind=kind, **payload)

        if callable(job_progress):
            job_progress(progress=payload)

    return progress, state
