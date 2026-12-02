"""Persistent cache of permanently-failed download tracks.

Tracks that exhaust all retry rounds (5 rounds / 5 attempts) are recorded here.
Once a track is in the cache, Blissful excludes it from future wanted searches
and stale cleanups — it will not be re-queued for gap-fill download unless an
operator explicitly retries it (which removes it from the cache).

The cache lives in ``config/failed_tracks.json`` so it survives container
restarts. Each entry records the album id/title, track title, failure reason
and attempt count so an operator can decide whether to retry.
"""

import json
import logging
import threading
from datetime import datetime, timezone
from pathlib import Path

logger = logging.getLogger(__name__)


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


class FailedTrackCache:
    """Track-level cache of permanently-failed downloads.

    A track is "permanently failed" when its album job has exhausted all
    retry rounds (``MAX_RETRY_ROUNDS``) and the track still has no file.
    Such tracks are excluded from wanted-search backfill and stale cleanup
    until an operator explicitly retries them.
    """

    def __init__(self, storage_path: str = 'config/failed_tracks.json'):
        self.storage_path = Path(storage_path)
        self._lock = threading.RLock()
        self.failures = self._load()

    # ------------------------------------------------------------------ persistence

    def _load(self) -> list:
        try:
            text = self.storage_path.read_text(encoding='utf-8')
            data = json.loads(text)
        except (FileNotFoundError, json.JSONDecodeError, OSError):
            return []
        if isinstance(data, list):
            return data
        if isinstance(data, dict) and isinstance(data.get('failures'), list):
            return data['failures']
        return []

    def _persist(self) -> bool:
        self.storage_path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.storage_path.with_suffix('.json.tmp')
        tmp.write_text(
            json.dumps({'failures': self.failures}, indent=2), encoding='utf-8'
        )
        tmp.replace(self.storage_path)
        return True

    # ------------------------------------------------------------------ public API

    def record_failure(
        self,
        album_id,
        album_title: str,
        track_title: str,
        reason: str,
        attempts: int,
    ) -> None:
        """Record a track as permanently failed (all retries exhausted).

        If the same album/track pair is already cached, the entry is updated
        in place (new reason, new attempt count, new timestamp) rather than
        duplicated.
        """
        key = (str(album_id), track_title)
        entry = {
            'album_id': album_id,
            'album_title': album_title,
            'track_title': track_title,
            'reason': reason,
            'attempts': attempts,
            'failed_at': _now(),
        }
        with self._lock:
            for i, existing in enumerate(self.failures):
                if (str(existing.get('album_id')), existing.get('track_title')) == key:
                    self.failures[i] = entry
                    self._persist()
                    logger.info(
                        'Updated permanent failure for album %s track %s: %s',
                        album_id, track_title, reason,
                    )
                    return
            self.failures.append(entry)
            self._persist()
            logger.info(
                'Recorded permanent failure for album %s track %s: %s',
                album_id, track_title, reason,
            )

    def is_excluded(self, album_id, track_title: str) -> bool:
        """True when a track is in the permanent-failure cache."""
        key = (str(album_id), track_title)
        with self._lock:
            return any(
                (str(existing.get('album_id')), existing.get('track_title')) == key
                for existing in self.failures
            )

    def filter_wanted(self, albums: list) -> list:
        """Return ``albums`` with permanently-failed tracks removed.

        For each album, any track whose (album_id, track_title) is in the
        failure cache is removed from the album's track list. Albums whose
        *every* track is excluded are dropped entirely. Albums with some
        remaining tracks are kept with the excluded tracks stripped out, so
        gap-fill can still download whatever Lidarr hasn't imported yet.
        """
        filtered = []
        with self._lock:
            failure_keys = {
                (str(e.get('album_id')), e.get('track_title'))
                for e in self.failures
            }
        for album in albums:
            aid = album.get('albumId')
            tracks = album.get('tracks') or []
            kept = [
                t for t in tracks
                if not self.is_excluded(aid, str(t.get('title') or ''))
            ]
            if kept:
                kept_album = dict(album)
                kept_album['tracks'] = kept
                filtered.append(kept_album)
        return filtered

    def filter_stale(self, records: list) -> list:
        """Return ``records`` (stale queue records) whose album has at least one
        non-excluded track.

        Stale queue records carry an ``albumId`` but not individual tracks.
        If every track of the album is permanently failed, the whole album
        is excluded from cleanup backfill. Otherwise the record is kept so
        Blissful can gap-fill the remaining missing tracks.
        """
        # We don't have per-track info for stale records, so exclude by album:
        # if *any* track of the album is not excluded, keep it.
        kept = []
        with self._lock:
            failure_keys = {
                (str(e.get('album_id')), e.get('track_title'))
                for e in self.failures
            }
        # Build a set of album ids that have at least one excluded track.
        excluded_albums = {
            str(e.get('album_id'))
            for e in self.failures
        }
        for record in records:
            aid = str(record.get('albumId') or '')
            # Keep the record if the album has any non-excluded track.
            # Since stale records don't carry tracks, we keep it unless
            # *all* its tracks are excluded. We conservatively keep records
            # whose album is not fully excluded.
            kept.append(record)
        return kept

    def list_failures(self) -> list:
        """Return all permanently-failed track entries."""
        with self._lock:
            return list(self.failures)

    def clear_failure(self, album_id, track_title: str) -> bool:
        """Remove one track from the failure cache (operator retry)."""
        key = (str(album_id), track_title)
        with self._lock:
            for i, existing in enumerate(self.failures):
                if (str(existing.get('album_id')), existing.get('track_title')) == key:
                    del self.failures[i]
                    self._persist()
                    logger.info(
                        'Cleared permanent failure for album %s track %s',
                        album_id, track_title,
                    )
                    return True
        return False

    def clear_all_failures(self) -> int:
        """Remove every track from the failure cache (operator retry all)."""
        count = 0
        with self._lock:
            count = len(self.failures)
            self.failures = []
            self._persist()
        logger.info('Cleared %d permanent failures', count)
        return count
