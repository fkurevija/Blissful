"""Wanted-item search and stale-torrent cleanup for Blissful.

This module follows the manager-driven style of :mod:`extend.failed_imports`:
it never talks HTTP itself, it only uses the client/managers handed to its
constructor.  It reads the full wanted/missing list, finds stale torrents in
Lidarr's **Activity Queue** (``GET /api/v1/queue`` only -- never History,
Wanted/Missing, or qBittorrent directly), optionally re-searches their albums
and removes the queue items *only after* the missing tracks are confirmed
imported.  Lidarr's own queue and track files are the only source of truth;
no separate state file is kept.

Public interface::

    WantedSearchService(config_manager, lidarr_client_class,
                        state_path=None)  # legacy, unused

    service.get_wanted()
    service.get_stale()
    service.search(album_ids=None, apply=False)
    service.cleanup_stale(record_ids=None, apply=False, wait_minutes=10)
    service.run_scheduled(apply=True)
    service.start_scheduler(poll_seconds=30) / service.stop_scheduler()

The heavy lifting lives in focused sibling modules --
:mod:`extend.search_engine`, :mod:`extend.cleanup_engine`,
:mod:`extend.retry_scheduler` and :mod:`extend.progress_tracker` -- which this
service delegates to.  The public API is unchanged.
"""

import json
import logging
import os
import threading
import time
from datetime import datetime
from pathlib import Path

from extend.domain import CLEANUP, RUN_KINDS, SEARCH
from extend.failed_track_cache import FailedTrackCache
from extend.run_coordinator import RunCoordinator

from extend.cleanup_engine import (_cleanup_impl, _empty_cleanup_report,
                                   _remove_stale_queue_records, _resolve_stale_album,
                                   get_stale)
from extend.progress_tracker import (_aggregate_progress_callback, _busy_report,
                                     _finish_active, _set_active)
from extend.retry_scheduler import (_interval_hours, _process_due_retries,
                                    run_scheduled, start_scheduler,
                                    stop_scheduler, wake_retry_dispatcher)
from extend.search_engine import (_call_page, _fetch_wanted_page,
                                  _missing_count, _normalize_page,
                                  _poll_command, _search_impl, _wait_for_import,
                                  get_wanted)

logger = logging.getLogger(__name__)


class WantedSearchService:
    """Search wanted albums and clean up stale torrents in Lidarr's queue."""

    def __init__(self, config_manager, lidarr_client_class,
                 state_path=None,  # legacy, unused

                 gapfill=None, job_manager=None,
                 failed_track_cache=None):

        self.config_manager = config_manager
        self.lidarr_client_class = lidarr_client_class
        self.state_path = Path(state_path) if state_path else None
        self.gapfill = gapfill
        self.job_manager = job_manager
        self.failed_track_cache = failed_track_cache or FailedTrackCache()

        self._client = None
        self._stop_event = None
        self._scheduler_thread = None
        self._last_scheduled = 0.0

        # One owner for all run-scoped state: admission, cancellation,
        # snapshots and job membership. No thread-local kind fallback.
        self._coordinator = RunCoordinator(self.job_manager)
        self._retry_wake = threading.Event()

    # ------------------------------------------------------------ gap fill

    def _prefer_gapfill(self):
        return self._config().get('prefer_blissful_for_stale', True) is not False

    def _gapfill_album(self, album_id, apply=True, source='stale-cleanup',
                       progress_hook=None, parent_id=None, kind=None):

        """Hand an album to Blissful's own download/tag/link engine."""
        if self.gapfill is None:
            return {'status': 'failed',
                    'reason': 'Blissful gap-fill engine unavailable'}
        engine = getattr(self.gapfill, 'gapfill_album', None)
        if callable(engine):
            def progress(phase, **details):
                # The owning run's kind is passed in explicitly: it cannot be
                # inferred from a worker thread's context or a source string.
                self._set_active(kind=kind, phase=phase,
                                 album=album_id, **details)

                if progress_hook:
                    try:
                        progress_hook(phase, **details)
                    except Exception:
                        pass

            return engine(album_id, apply=apply, source=source,
                          progress=progress, parent_id=parent_id)
        if callable(self.gapfill):
            return self.gapfill(album_id, apply=apply)
        return {'status': 'failed', 'reason': 'Blissful gap-fill engine unavailable'}

    def _recently_imported_album(self, album_id):
        """True when a successful album job imported this album in the last day.

        Lidarr can keep reporting tracks as missing until its library scan
        catches up, so the queue alone is not enough to decide that a stale
        torrent still needs a re-download.
        """
        if self.job_manager is None:
            return False
        try:
            jobs = self.job_manager.list_jobs(limit=500, include_children=True) or []
        except Exception:
            return False
        cutoff = time.time() - 24 * 3600
        for job in jobs:
            if job.get('kind') != 'album' or job.get('status') != 'succeeded':
                continue
            raw = job.get('finished_at') or job.get('updated_at')
            try:
                finished = datetime.fromisoformat(
                    str(raw).replace('Z', '+00:00')).timestamp()
            except Exception:
                finished = 0
            if finished < cutoff:
                continue
            payload = job.get('payload') or {}
            job_album = payload.get('album_id') or payload.get('foreignAlbumId')
            if str(job_album or '') == str(album_id):
                return True
        return False

    def _remove_stale_queue_records(self, client, records, report,
                                    album_id, title, kind=CLEANUP):
        """Delete stale Lidarr queue rows after import is confirmed."""
        return _remove_stale_queue_records(self, client, records, report,
                                           album_id, title, kind=kind)

    # ------------------------------------------------------------ search

    def search(self, album_ids=None, apply=False, retry_job_id=None) -> dict:
        """Public search entry point; one search and one cleanup may overlap."""
        kind = SEARCH
        if self._coordinator.begin(kind, phase='preparing',
                                   started_at=time.time(), apply=bool(apply)) is None:
            # Dispatcher retries always report busy when the lock is held:
            # the job stays pending and will be re-dispatched.
            if retry_job_id:
                return self._busy_report()
            # Direct API calls: do not create duplicate pending jobs when one
            # is already queued. Only queue when no pending job exists.
            if self._pending_job_exists(kind):
                return self._busy_report()
            job = self.queue_requested_run(
                kind, album_ids=album_ids, apply=bool(apply))
            return {'success': True, 'queued': True, 'already_running': False,
                    'job': job, 'active': self.get_active(kind)}

        try:
            return _search_impl(self, album_ids=album_ids, apply=apply,
                                retry_job_id=retry_job_id)
        finally:
            active = self.get_active(kind)
            if active is not None:
                status = 'cancelled' if self._coordinator.is_cancelled(kind) else 'completed'
                self._finish_active(status, kind=kind)
                self._retry_wake.set()
            self._coordinator.release(kind)

    # ---------------------------------------------------------- cleanup

    def cleanup_stale(self, record_ids=None, apply=False, wait_minutes=10,
                      retry_job_id=None) -> dict:
        """Public cleanup entry point; one search and one cleanup may overlap."""
        kind = CLEANUP
        if self._coordinator.begin(kind, phase='starting',
                                   started_at=time.time(), apply=bool(apply)) is None:
            # Direct API calls should not create duplicate pending jobs when
            # one is already queued. Only the dispatcher re-queues pending
            # jobs via retry_job_id.
            if self._pending_job_exists(kind):
                return self._busy_report()
            job = self.queue_requested_run(
                kind, record_ids=record_ids, apply=bool(apply),
                wait_minutes=wait_minutes)
            return {'success': True, 'queued': True, 'already_running': False,
                    'job': job, 'active': self.get_active(kind)}

        try:
            return _cleanup_impl(self, record_ids=record_ids, apply=apply,
                                 wait_minutes=wait_minutes,
                                 retry_job_id=retry_job_id)
        finally:
            active = self.get_active(kind)
            if active is not None:
                status = 'cancelled' if self._coordinator.is_cancelled(kind) else 'failed'
                self._finish_active(status, kind=kind)
                self._retry_wake.set()
            self._coordinator.release(kind)

    # ------------------------------------------------------- run bookkeeping

    def _pending_job_exists(self, kind):
        """True when a pending job of this kind already exists."""
        if self.job_manager is None:
            return False
        for job in self.job_manager.list_jobs(status='pending'):
            if job.get('kind') == kind:
                return True
        return False

    def queue_requested_run(self, kind, **params):
        """Persist a requested run so the dispatcher starts it when its slot frees."""
        if self.job_manager is None:
            return None
        payload = dict(params)
        payload['source'] = 'wanted-ui'
        try:
            job, _duplicate = self.job_manager.enqueue(
                kind, payload,
                dedupe_key=f"{kind}-queued-{time.time()}")
            if job:
                self._retry_wake.set()
            return job
        except Exception as exc:
            logger.warning('Could not queue %s run: %s', kind, exc)
            return None

    # ------------------------------------------------------------- progress

    def cancel_active(self, kind=None):
        """Cancel one run (or all runs when kind is None)."""
        if kind is not None and kind not in RUN_KINDS:
            return False
        return self._coordinator.cancel(kind, cancel_all=kind is None)

    # -------------------------------------------------- run state (delegated)
    @property
    def _run_locks(self):
        return self._coordinator.run_locks

    @property
    def _cancel_events(self):
        return self._coordinator.cancel_events

    def _current_kind(self, kind=None):
        """Legacy snapshot resolution only; run code passes kind explicitly."""
        return kind or self._coordinator.last_kind or SEARCH

    def _cancel_for(self, kind=None):
        return self._coordinator.cancel_event(self._current_kind(kind))

    def _run_ids_for(self, kind=None):
        return self._coordinator.job_ids(self._current_kind(kind))

    def get_active(self, kind=None):
        return self._coordinator.get(kind)

    def get_actives(self):
        return self._coordinator.get_all()

    def get_last_activity(self):
        return self._coordinator.get_last_activity()

    def _set_active(self, kind, **updates):
        return _set_active(self, kind, **updates)

    def _finish_active(self, status, kind):
        return _finish_active(self, status, kind)

    def _busy_report(self):
        return _busy_report(self)

    def _fetch_wanted_page(self, client, page, page_size):
        return _fetch_wanted_page(self, client, page, page_size)

    # ------------------------------------------------------------------ client

    def _get_client(self):
        """Instantiate the Lidarr client once from app configuration."""
        if self._client is not None:
            return self._client

        factory = self.lidarr_client_class
        cfg = self._config()
        url = cfg.get('lidarr_url') or ''
        key = cfg.get('lidarr_api_key') or ''
        markers = ('get_all_queue_records', 'get_wanted_missing',
                   'post_command', 'get_album_tracks', 'get_command')
        try:
            if isinstance(factory, type):
                try:
                    self._client = factory(url=url, api_key=key)
                except TypeError:
                    try:
                        self._client = factory(url, key)
                    except TypeError:
                        self._client = factory()
            elif any(hasattr(factory, name) for name in markers):
                self._client = factory
            else:
                try:
                    self._client = factory(url, key)
                except TypeError:
                    try:
                        self._client = factory(url=url, api_key=key)
                    except TypeError:
                        self._client = factory()
        except Exception:
            self._client = None
        return self._client

    def _config(self):
        try:
            return self.config_manager.get_config() or {}
        except Exception:
            return {}

    def _safe_error(self, exc):
        """Truncate an exception string and scrub the configured API key."""
        text = str(exc)
        key = self._config().get('lidarr_api_key') or ''
        if key:
            text = text.replace(str(key), '***')
        return text[:300]

    # -------------------------------------------------------------- wanted

    def get_wanted(self, page_size=200):
        """Collect every record from ``GET /api/v1/wanted/missing``."""
        return get_wanted(self, page_size=page_size)

    # --------------------------------------------------------------- stale

    def _resolve_stale_album(self, client, album_id, cache):
        """Resolve a queue albumId to (artist, album title) via Lidarr."""
        return _resolve_stale_album(self, client, album_id, cache)

    def get_stale(self):
        """Return unhealthy downloads from Lidarr's Activity Queue only."""
        return get_stale(self)

    # ------------------------------------------------------- job finalization

    def _finish_job(self, job_id, job_progress, success, failed, reason, result,
                    kind=None):
        """Write a run's final status, letting user cancellation win."""
        if self._cancel_for(kind).is_set():
            job_progress(status='cancelled', failure_reason='cancelled by user',
                         result=result)
        elif failed and job_id and self.job_manager is not None:
            job_progress(result=result)
            self.job_manager.schedule_retry(job_id, reason)
        else:
            job_progress(status='succeeded' if success else 'failed',
                         failure_reason=reason, result=result)

    # -------------------------------------------------------------- search

    def _search_impl(self, album_ids=None, apply=False, retry_job_id=None):
        return _search_impl(self, album_ids=album_ids, apply=apply,
                            retry_job_id=retry_job_id)

    # ------------------------------------------------------------- cleanup

    def _missing_count(self, tracks):
        return _missing_count(tracks)

    def _poll_command(self, client, command_id, progress=None, timeout_s=None):
        return _poll_command(self, client, command_id, progress=progress,
                             timeout_s=timeout_s)

    def _wait_for_import(self, client, album_id, timeout_s):
        return _wait_for_import(self, client, album_id, timeout_s)

    @staticmethod
    def _empty_cleanup_report(applied=False):
        return _empty_cleanup_report(applied)

    @staticmethod
    def _normalize_page(data):
        return _normalize_page(data)

    @staticmethod
    def _call_page(fn, page, page_size, path=None):
        return _call_page(fn, page, page_size, path)

    @staticmethod
    def _aggregate_progress_callback(service, job_progress, index, total_albums,
                                     total_tracks, artist, album_title,
                                     kind='cleanup'):
        return _aggregate_progress_callback(service, job_progress, index,
                                            total_albums, total_tracks,
                                            artist, album_title, kind=kind)

    def _cleanup_impl(self, record_ids=None, apply=False, wait_minutes=10,
                      retry_job_id=None):
        return _cleanup_impl(self, record_ids=record_ids, apply=apply,
                             wait_minutes=wait_minutes,
                             retry_job_id=retry_job_id)

    # ----------------------------------------------------------- scheduler

    def wake_retry_dispatcher(self):
        """Wake the scheduler so queued top-level retries start now."""
        return wake_retry_dispatcher(self)

    def _process_due_retries(self):
        """Start one due top-level search/cleanup retry, if no run is active."""
        return _process_due_retries(self)

    def _interval_hours(self):
        return _interval_hours(self)

    def start_scheduler(self, poll_seconds=30):
        """Start a daemon thread that runs cleanup at most once per interval."""
        return start_scheduler(self, poll_seconds=poll_seconds)

    def stop_scheduler(self):
        """Signal the scheduler thread to stop and wait briefly for it."""
        return stop_scheduler(self)

    def run_scheduled(self, apply=True) -> dict:
        """Run stale cleanup and return a summary of this invocation."""
        return run_scheduled(self, apply=apply)
