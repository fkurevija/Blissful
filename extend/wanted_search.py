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

"""



import json

import logging

import os

import threading

import time
from datetime import datetime

from pathlib import Path

logger = logging.getLogger(__name__)

from extend.domain import CLEANUP, RUN_KINDS, SEARCH
from extend.failed_track_cache import FailedTrackCache
from extend.job_manager import MAX_JOB_ATTEMPTS
from extend.run_coordinator import RunCoordinator
from extend.orchestration import coerce_ids





# Queue error text that Lidarr emits for a torrent Blissful can repair.

UNHEALTHY_PATTERNS = (

    'stalled with no connections',

    'no files found are eligible',

    'unable to communicate',

    'download client',

    'downloading metadata',

    'stalled',

)



_COMMAND_TERMINAL = {

    'completed', 'complete', 'succeeded', 'success',

    'failed', 'error', 'cancelled', 'canceled', 'timeout',

}

_COMMAND_OK = {'completed', 'complete', 'succeeded', 'success'}



_POLL_INTERVAL_S = 2

_COMMAND_TIMEOUT_S = 180

_MAX_WANTED_PAGES = 200





def _lower(value):

    return str(value or '').lower()





def _record_text(record):

    """Build the searchable error text for a Lidarr queue record."""

    if not isinstance(record, dict):

        return ''

    parts = [str(record.get('errorMessage') or ''), str(record.get('text') or '')]

    messages = record.get('statusMessages') or []

    if isinstance(messages, (dict, str)):

        messages = [messages]

    for message in messages:

        if isinstance(message, dict):

            parts.append(str(message.get('title') or ''))

            parts.append(str(message.get('message') or ''))

            parts.append(str(message.get('text') or ''))

        else:

            parts.append(str(message or ''))

    return ' '.join(parts)





def _safe_label(record):

    """A plain, bounded, human-readable label - never a path or secret."""

    album = str((record or {}).get('albumTitle') or '')

    title = str((record or {}).get('title') or '')

    if album and title:

        label = '%s - %s' % (album, title)

    else:

        label = album or title or 'Wanted album %s' % ((record or {}).get('id') or '')

    # Drop control characters; keep ordinary whitespace only.

    label = ''.join(ch for ch in label if ch >= ' ' or ch in '\t')

    return label.strip()[:200]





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
        self._set_active(kind=kind, phase='removing stale queue entry',
                         imported=len(report['imported']))
        for record in records:
            record_id = record.get('id')
            try:
                result = client.delete_queue_item(
                    record_id,
                    remove_from_client=bool(self._config().get(
                        'stale_cleanup_remove_from_client', True)),
                    blocklist=False, skip_redownload=True)
            except Exception as exc:
                report['errors'].append(self._safe_error(exc))
                report['kept'].append(record_id)
                continue
            if not result.get('success'):
                # A failed delete is a failure, not a silent success.
                report['errors'].append(
                    str((result or {}).get('error', 'delete failed')))
                report['kept'].append(record_id)
                continue
            report['deleted'].append(record_id)
        self._set_active(deleted=len(report['deleted']),
                         kept=len(report['kept']),
                         errors=len(report['errors']),
                         skipped=len(report['skipped']))

    # --------------------------------------------------------- single flight

    def _busy_report(self):

        return {

            'success': False,

            'already_running': True,

            'error': 'A wanted search or cleanup is already running',

            'active': self.get_active(),

        }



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
            return self._search_impl(album_ids=album_ids, apply=apply,
                                     retry_job_id=retry_job_id)
        finally:
            active = self.get_active(kind)
            if active is not None:
                status = 'cancelled' if self._coordinator.is_cancelled(kind) else 'completed'
                self._finish_active(status, kind=kind)
                self._retry_wake.set()
            self._coordinator.release(kind)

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
            return self._cleanup_impl(record_ids=record_ids, apply=apply,
                                      wait_minutes=wait_minutes,
                                      retry_job_id=retry_job_id)
        finally:
            active = self.get_active(kind)
            if active is not None:
                status = 'cancelled' if self._coordinator.is_cancelled(kind) else 'failed'
                self._finish_active(status, kind=kind)
                self._retry_wake.set()
            self._coordinator.release(kind)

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
        return self._coordinator.update(kind, **updates)

    def _finish_active(self, status, kind):
        return self._coordinator.finish(kind, status)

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



    # -------------------------------------------------------------- pagination
    # -------------------------------------------------------------- pagination

    @staticmethod

    def _normalize_page(data):

        """Return ``(records, total_or_None)`` from a client page response."""

        if data is None:

            return [], None

        if hasattr(data, 'json') and callable(data.json):

            try:

                data = data.json()

            except Exception:

                return [], None

        if isinstance(data, list):

            return data, None

        if isinstance(data, dict):

            records = data.get('records')

            if records is None:

                records = data.get('items') or data.get('data') or []

            total = data.get('totalRecords')

            if total is None:

                total = data.get('total') or data.get('totalItems')

            try:

                total = int(total) if total is not None else None

            except (TypeError, ValueError):

                total = None

            return (records if isinstance(records, list) else []), total

        return [], None



    @staticmethod

    def _call_page(fn, page, page_size, path=None):

        """Try common call signatures for a paged client method."""

        variants = [

            ((), {'page': page, 'page_size': page_size}),

            ((), {'page': page, 'pageSize': page_size}),

            ((page, page_size), {}),

            ((page,), {}),

            ((), {}),

        ]

        for args, kwargs in variants:

            try:

                return fn(*args, **kwargs)

            except TypeError:

                continue

            except Exception:

                return None

        return None



    def _fetch_wanted_page(self, client, page, page_size):

        """Fetch one wanting/missing page using whatever the client offers."""

        path = '/api/v1/wanted/missing'

        for name in ('get_wanted_missing', 'get_wanted', 'get_wanted_albums',

                     'get_missing_wanted'):

            fn = getattr(client, name, None)

            if callable(fn):

                data = self._call_page(fn, page, page_size, path)

                if data is not None:

                    return data

        # Fall back to a generic GET helper on the client.

        params = {'page': page, 'pageSize': page_size}

        for name in ('get', 'get_json', 'request'):

            fn = getattr(client, name, None)

            if not callable(fn):

                continue

            for args, kwargs in (

                ((path,), {'params': params}),

                ((path,), params),

            ):

                try:

                    data = fn(*args, **kwargs)

                except TypeError:

                    continue

                except Exception:

                    return None

                if data is not None:

                    return data

        return None



    # ------------------------------------------------------------------ wanted

    def get_wanted(self, page_size=200) -> list:

        """Collect every record from ``GET /api/v1/wanted/missing``."""

        try:

            page_size = max(1, int(page_size))

        except (TypeError, ValueError):

            page_size = 200

        client = self._get_client()

        results = []

        seen = set()

        page = 1

        while page <= _MAX_WANTED_PAGES:

            data = self._fetch_wanted_page(client, page, page_size)

            if data is None:

                break

            records, total = self._normalize_page(data)

            if not records:

                break

            added = 0

            for record in records:

                if not isinstance(record, dict):

                    continue

                key = record.get('id')

                if key is None:

                    key = json.dumps(record, sort_keys=True, default=str)

                if key in seen:

                    continue

                seen.add(key)

                artist_obj = record.get('artist') or {}

                artist_name = str(artist_obj.get('artistName') or '')

                secondary = record.get('secondaryTypes') or []

                album_type = str(record.get('albumType') or '')

                stats = record.get('statistics') or {}

                try:

                    missing = max(0, int(stats.get('totalTrackCount', 0)) -

                                  int(stats.get('trackFileCount', 0)))

                except (TypeError, ValueError):

                    missing = 0

                results.append({

                    'id': record.get('id'),

                    'albumId': record.get('id') or record.get('albumId'),

                    'artistId': record.get('artistId'),

                    'artist': artist_name,

                    'title': str(record.get('title') or record.get('albumTitle') or ''),

                    'albumType': album_type,

                    'secondaryTypes': [str(t) for t in secondary],

                    'releaseDate': str(record.get('releaseDate') or ''),

                    'missing': missing,

                    'monitored': bool(record.get('monitored', False)),

                    'label': _safe_label(record),

                })

                added += 1

            if added == 0:

                break

            if total is not None and len(seen) >= total:

                break

            if total is None and len(records) < page_size:

                break

            page += 1

        return results



    # ------------------------------------------------------------------- stale

    def _resolve_stale_album(self, client, album_id, cache):

        """Resolve a queue albumId to (artist, album title) via Lidarr.



        Activity Queue records carry only IDs, not names. Results are

        cached per call since several queue rows can share one albumId.

        Never raises; returns empty strings on failure.

        """

        if not album_id:

            return '', ''

        key = str(album_id)

        if key in cache:

            return cache[key]

        resolved = ('', '')

        try:

            album = client.get_album(album_id) or {}

            if isinstance(album, dict):

                artist = str((album.get('artist') or {}).get('artistName')

                             or album.get('artistName') or '')

                title = str(album.get('title') or '')

                resolved = (artist, title)

        except Exception:

            pass

        cache[key] = resolved

        return resolved



    def get_stale(self) -> list:

        """Return unhealthy downloads from Lidarr's Activity Queue only.

        Candidates come exclusively from ``GET /api/v1/queue`` (the
        Activity > Queue tab), read via ``get_all_queue_records()`` and
        paginated at 200/page. Blissful never reads Lidarr's History, the
        Wanted/Missing list, or qBittorrent directly for stale-torrent
        detection. Every returned record therefore carries the queue
        identity (``id`` and ``downloadId``) of a tracked download.
        """

        client = self._get_client()

        if client is None:

            return []

        try:

            queue = client.get_all_queue_records(page_size=200)

        except Exception:

            queue = []

        if isinstance(queue, dict):

            queue = queue.get('records') or []

        if not isinstance(queue, list):

            queue = []



        album_cache = {}

        ordered = []

        by_download = {}

        for record in queue:

            if not isinstance(record, dict):

                continue

            # Only tracked downloads from the Activity Queue are eligible.
            # Lidarr gives every queue item a numeric id and a downloadId;
            # anything lacking them is not a live queue download and is
            # ignored (e.g. a stray/history-style record).
            if record.get('id') is None or not record.get('downloadId'):

                continue

            text = _lower(_record_text(record))

            if not any(pattern in text for pattern in UNHEALTHY_PATTERNS):

                continue

            album_id = record.get('albumId')

            artist_name, album_title = self._resolve_stale_album(

                client, album_id, album_cache)

            projected = {

                'id': record.get('id'),

                'albumId': album_id,

                'downloadId': record.get('downloadId'),

                # Show resolved Lidarr metadata, not the raw torrent title

                # (which is often just a download hash).

                'title': album_title or str(record.get('title') or ''),

                'artist': artist_name,

                'albumTitle': album_title,

                'downloadTitle': str(record.get('title') or ''),

                'errorMessage': str(record.get('errorMessage') or ''),

                'trackedDownloadState': record.get('trackedDownloadState') or '',

            }

            download_id = record.get('downloadId')

            if download_id:

                if download_id in by_download:

                    # Keep one record per download, preferring one with an album.

                    index = by_download[download_id]

                    if not ordered[index].get('albumId') and projected.get('albumId'):

                        ordered[index] = projected

                    continue

                by_download[download_id] = len(ordered)

            ordered.append(projected)

        return ordered



    def _finish_job(self, job_id, job_progress, success, failed, reason, result, kind=None):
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

    # ------------------------------------------------------------------ search

    def _search_impl(self, album_ids=None, apply=False, retry_job_id=None) -> dict:

        """Search all wanted albums or a selected subset (dry-run by default)."""

        if self._config().get('wanted_search_enabled') is False:

            return {'success': False, 'error': 'Wanted search is disabled'}



        apply = bool(apply)

        ids = coerce_ids(album_ids)

        mode = 'selected' if ids else 'all'

        wanted = self.get_wanted()

        if ids:

            selected = {str(value) for value in ids}

            wanted = [item for item in wanted

                      if str(item.get('albumId')) in selected]

        report = {

            'success': True,

            'mode': mode,

            'count': len(wanted),

            'applied': apply,

            'command_id': None,

            'note': '',

            'fallback': [],

        }

        if not apply:

            report['note'] = 'dry run - no command or download'

            report['albums'] = [{'album': item.get('albumId'),

                                 'title': item.get('title')} for item in wanted]

            return report



        client = self._get_client()

        if client is None:

            report['success'] = False

            report['error'] = 'Lidarr client unavailable'

            return report



        search_job = None

        if self.job_manager is not None:

            try:

                if retry_job_id:
                    search_job = self.job_manager.get_job(retry_job_id)
                    _duplicate = False
                else:
                    search_job, _duplicate = self.job_manager.enqueue('search', {

                    'mode': mode,

                    'album_ids': ids,

                    'count': len(wanted),

                    'source': 'wanted-search',
                    'apply': bool(apply),

                }, dedupe_key='wanted-search-run-%s' % time.time())
                if search_job:
                    self._run_ids_for().add(search_job['id'])
                    self._set_active(kind=SEARCH, run_job_id=search_job['id'])

                if search_job:

                    self.job_manager.update_job(

                        search_job['id'], status='running',

                        progress={'phase': 'starting', 'processed': 0,

                                  'total': len(wanted)})

            except Exception:

                search_job = None



        def job_progress(**changes):

            if search_job:

                try:

                    self.job_manager.update_job(search_job['id'], **changes)

                except Exception:

                    pass



        try:

            if ids:

                response = client.post_command('AlbumSearch', albumIds=ids)

            else:

                response = client.post_command('MissingAlbumSearch')

        except Exception as exc:

            report['success'] = False

            report['error'] = self._safe_error(exc)

            return report



        command_id = (response or {}).get('id') if isinstance(response, dict) else None

        if not command_id:

            report['success'] = False

            report['error'] = 'Lidarr did not return a command id'

            return report

        report['command_id'] = command_id



        def progress(phase, **details):

            self._set_active(phase=phase, kind='search', mode=mode,

                             count=len(wanted), **details)

            job_progress(progress={'phase': phase, **details})



        progress('Lidarr search queued', command_status='queued')

        try:

            minutes = int(self._config().get('lidarr_command_timeout_minutes', 30) or 30)

        except (TypeError, ValueError):

            minutes = 30

        command = self._poll_command(client, command_id, progress=progress,

                                     timeout_s=max(60, minutes * 60))

        status = _lower(command.get('status'))

        report['command_status'] = status

        report['command_message'] = str(command.get('message') or '')[:200]

        progress('Lidarr search finished', command_status=status)

        if status not in _COMMAND_OK:

            report['success'] = False

            report['error'] = (report['command_message'] or

                               'Lidarr search did not complete')

        job_progress(command_status=status)



        # Lidarr searches torrents first. Anything it still cannot source is

        # handed to Blissful's own yt-dlp bridge, which is why users come here.

        if self._config().get('prefer_blissful_for_wanted', True) is not False:

            progress('checking Lidarr results', command_status=status)

            # After Lidarr's search completes, re-check which albums Lidarr still
            # considers missing. Albums that disappeared from wanted/missing were
            # handled by Lidarr (search results found) and should not be backfilled
            # by Blissful, even if the queue item was later removed.
            post_search_ids = None
            try:
                post_search = self.get_wanted() or []
                post_search_ids = {
                    str(item.get('albumId')) for item in post_search if item.get('albumId')
                }
            except Exception:
                post_search_ids = None

            progress_hook = None

            index = 0

            total_albums = len(wanted)

            # Build the download track list: resolve each wanted album through
            # metadata providers (first match wins) and count its missing tracks
            # from Lidarr. This gives an accurate grand total before any gap-fill
            # begins, and the running total is emitted live so the job toast,
            # table and details pane all agree.
            progress('building download track list', command_status=status)
            logger.info('building download track list: %d albums',
                        len(wanted))

            dl_mgr = getattr(self.gapfill, 'download_manager', None)
            provider_order = dl_mgr._metadata_order() if dl_mgr else []

            grand_total_tracks = 0
            albums_processed = 0
            for item in wanted:
                if self._cancel_for().is_set():
                    report['cancelled'] = True
                    break

                aid = item.get('albumId')
                if not aid:
                    continue

                # Skip albums Lidarr already handled (results found)
                if post_search_ids is not None and str(aid) not in post_search_ids:
                    continue

                # Query metadata providers in order, accept first match.
                if dl_mgr:
                    try:
                        artist = item.get('artist') or ''
                        title = item.get('title') or ''
                        album = item.get('title') or ''
                        orig_order = None
                        orig_order = dl_mgr._cfg(
                            'metadata_provider_order', None)
                        for provider in provider_order:
                            try:
                                dl_mgr._config_cache['metadata_provider_order'] = [provider]
                                refined = dl_mgr._refine_search_query(
                                    artist, title, album)
                                if refined:
                                    break
                            except Exception:
                                continue
                    except Exception:
                        pass
                    finally:
                        try:
                            dl_mgr._config_cache['metadata_provider_order'] = orig_order
                        except Exception:
                            pass

                # Count missing tracks from Lidarr for this album.
                try:
                    tracks = client.get_album_tracks(aid) or []
                except Exception:
                    tracks = []
                # Exclude permanently failed tracks from backfill.
                if self.failed_track_cache:
                    tracks = [t for t in tracks
                              if not self.failed_track_cache.is_excluded(
                                  aid, str(t.get('title') or ''))]
                missing = self._missing_count(tracks)
                grand_total_tracks += missing
                albums_processed += 1

                # Emit live progress to the toast only (no job log entry per
                # album). The job table/details pane get one final update below.
                self._set_active(phase='building download track list',
                                 kind='search', mode=mode,
                                 count=len(wanted),
                                 command_status=status,
                                 total_tracks=grand_total_tracks,
                                 current_tracks=grand_total_tracks,
                                 albums_processed=albums_processed,
                                 total_albums=total_albums)

            # One job-progress update for the pre-scan phase: drives the job
            # table/details pane and writes a single log entry.
            job_progress(progress={'phase': 'building download track list',
                                   'command_status': status,
                                   'total_tracks': grand_total_tracks or 1,
                                   'current_tracks': grand_total_tracks,
                                   'albums_processed': albums_processed,
                                   'total_albums': total_albums})

            progress('checking Lidarr results', command_status=status,
                     total_tracks=grand_total_tracks or 1)

            for index, item in enumerate(wanted, 1):

                if self._cancel_for().is_set():

                    report['cancelled'] = True

                    break

                aid = item.get('albumId')

                if not aid:

                    continue

                aid_str = str(aid)
                if post_search_ids is not None and aid_str not in post_search_ids:
                    # Lidarr handled this album after its search (results found);
                    # skip Blissful backfill even if the queue item was removed.
                    continue

                try:

                    tracks = client.get_album_tracks(aid) or []

                except Exception:

                    tracks = []

                if self._missing_count(tracks) == 0:

                    continue

                artist = item.get('artist') or ''

                album_title = item.get('title') or ''

                if progress_hook is None:

                    progress_hook, progress_state = self._aggregate_progress_callback(

                        self, progress, index, total_albums,

                        grand_total_tracks or 1, artist, album_title,

                        kind='search',

                    )

                try:

                    gap = self._gapfill_album(

                        aid, apply=True, source='wanted-search-fallback', kind=SEARCH,

                        progress_hook=progress_hook,

                        parent_id=(search_job or {}).get('id'),

                    ) or {}

                except Exception as exc:

                    gap = {'status': 'failed', 'reason': self._safe_error(exc)}

                gap_status = _lower(str(gap.get('status') or ''))

                report['fallback'].append({

                    'album': aid,

                    'title': item.get('title', ''),

                    'status': gap_status,

                    'reason': str(gap.get('reason') or '')[:200],

                    'missing': self._missing_count(tracks),

                })


                if gap_status not in ('succeeded', 'success', 'skipped'):

                    report['success'] = False

            progress('search finished', fallback=len(report['fallback']),
                     total_tracks=grand_total_tracks or 1)

        search_result = {'command': status, 'albums': len(wanted),

                         'blissful_fallback': len(report['fallback'])}

        search_reason = None if report['success'] else report.get('error', '')

        self._finish_job(search_job['id'] if search_job else None, job_progress,

                         bool(report['success']), not bool(report['success']),

                         search_reason, search_result, kind=SEARCH)

        return report



    # ----------------------------------------------------------------- cleanup

    @staticmethod

    def _missing_count(tracks):

        if not isinstance(tracks, list):

            return 0

        return sum(1 for track in tracks

                   if isinstance(track, dict) and track.get('hasFile') is False)



    def _poll_command(self, client, command_id, progress=None, timeout_s=None):

        deadline = time.monotonic() + (timeout_s or _COMMAND_TIMEOUT_S)

        last = {}

        while time.monotonic() < deadline:

            if self._cancel_for().is_set():

                return {'status': 'cancelled', 'message': 'cancelled by user'}

            try:

                last = client.get_command(command_id) or {}

            except Exception as exc:

                return {'status': 'failed', 'message': self._safe_error(exc)}

            if not isinstance(last, dict):

                last = {}

            if progress:

                try:

                    progress('waiting for Lidarr command',

                             command_id=command_id,

                             command_status=_lower(last.get('status')) or 'queued')

                except Exception:

                    pass

            if _lower(last.get('status')) in _COMMAND_TERMINAL:

                return last

            time.sleep(_POLL_INTERVAL_S)

        return {'status': 'timeout', 'message': 'command poll timeout'}



    def _wait_for_import(self, client, album_id, timeout_s):

        """Wait until no track of the album is still missing its file."""

        deadline = time.monotonic() + timeout_s

        last_error = ''

        while time.monotonic() < deadline:

            if self._cancel_for().is_set():

                return False, 'cancelled by user'

            try:

                tracks = client.get_album_tracks(album_id) or []

                if not isinstance(tracks, list):

                    tracks = []

            except Exception as exc:

                last_error = self._safe_error(exc)

                time.sleep(_POLL_INTERVAL_S)

                continue

            if self._missing_count(tracks) == 0:

                return True, ''

            time.sleep(_POLL_INTERVAL_S)

        return False, (last_error or

                       'import not complete for album %s after %s minutes'

                       % (album_id, int(timeout_s // 60)))



    @staticmethod

    def _empty_cleanup_report(applied=False):

        report = {

            'applied': bool(applied),

            'scanned': [],

            'searched': [],

            'imported': [],

            'deleted': [],

            'kept': [],

            'skipped': [],

            'errors': [],

        }

        report['counts'] = {key: 0 for key in

                            ('scanned', 'searched', 'imported', 'deleted',

                             'kept', 'skipped', 'errors')}

        return report



    @staticmethod

    def _aggregate_progress_callback(service, job_progress, index, total_albums,

                                     total_tracks, artist, album_title,
                                     kind='cleanup'):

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





    def _cleanup_impl(self, record_ids=None, apply=False, wait_minutes=10,
                      retry_job_id=None) -> dict:

        """Re-search and remove stale queue items once their files are imported.



        One bad album never aborts the rest; it is recorded in ``skipped`` or

        ``errors`` and the loop continues.  Dry runs never post commands,

        never delete queue items and never write state.

        """

        apply = bool(apply)

        report = self._empty_cleanup_report(apply)



        # One top-level cleanup job represents the whole run. Per-album

        # import jobs are children; their log lines mirror into this job.

        cleanup_job = None

        if self.job_manager is not None:

            try:

                if retry_job_id:
                    cleanup_job = self.job_manager.get_job(retry_job_id)
                    _duplicate = False
                else:
                    cleanup_job, _duplicate = self.job_manager.enqueue(

                    'cleanup', {'mode': 'stale-cleanup', 'apply': bool(apply),

                                'source': 'stale-cleanup',
                                'record_ids': record_ids,
                                'wait_minutes': wait_minutes},

                    dedupe_key='stale-cleanup-run-%s' % time.time())

                if cleanup_job:
                    self._run_ids_for().add(cleanup_job['id'])
                    self._set_active(kind=CLEANUP, run_job_id=cleanup_job['id'])

                    self.job_manager.update_job(cleanup_job['id'],

                                                status='running',

                                                progress={'phase': 'scanning'})

                    self.job_manager.append_log(cleanup_job['id'], 'started',

                                                phase='scanning',

                                                source='stale-cleanup')

            except Exception:

                cleanup_job = None



        cleanup_job_id = cleanup_job['id'] if cleanup_job else None



        def job_progress(**changes):

            if cleanup_job_id:

                try:

                    self.job_manager.update_job(cleanup_job_id, **changes)

                except Exception:

                    pass

        self._set_active(kind='cleanup', apply=apply, phase='scanning',

                         started_at=time.time(), scanned=0, searched=0,

                         imported=0, deleted=0, kept=0, skipped=0, errors=0)

        stale = self.get_stale()

        if record_ids is not None:

            selected = {str(value) for value in record_ids}

            stale = [record for record in stale

                     if str(record.get('id')) in selected]

        report['scanned'] = list(stale)

        self._set_active(kind=CLEANUP, phase='searching', scanned=len(stale))



        by_album = {}

        for record in stale:

            album_id = record.get('albumId')

            if not album_id:

                report['skipped'].append({'id': record.get('id'),

                                          'reason': 'no album id'})

                continue

            by_album.setdefault(album_id, []).append(record)



        client = self._get_client()

        if client is None:

            report['errors'].append('Lidarr client unavailable')

            report['counts'] = {key: len(report[key]) for key in

                                ('scanned', 'searched', 'imported', 'deleted',

                                 'kept', 'skipped', 'errors')}

            self._finish_active('failed', kind=CLEANUP)

            return report

        try:

            wait_s = max(1, int(float(wait_minutes)) * 60)

        except (TypeError, ValueError):

            wait_s = 600



        progress = {}
        progress_hook = None
        progress_state = {'done_before': 0}
        total_albums = len(by_album)

        # Pre-compute per-album missing counts and the grand total so the
        # running progress shows cumulative current / grand total
        # (e.g. 70/100) instead of cumulative current / per-album total
        # (e.g. 70/1).
        baseline_cache = {}
        grand_total_tracks = 0
        for aid in by_album:
            baseline = client.get_album_tracks(aid) or []
            # Exclude permanently failed tracks from backfill.
            if self.failed_track_cache:
                baseline = [t for t in baseline
                            if not self.failed_track_cache.is_excluded(
                                aid, str(t.get('title') or ''))]
            missing = self._missing_count(baseline)
            baseline_cache[aid] = (baseline, missing)
            grand_total_tracks += missing



        for index, (album_id, records) in enumerate(by_album.items(), 1):

            if self._cancel_for().is_set():

                report['cancelled'] = True

                break

            title = next((str(record.get('title') or '') for record in records

                          if record.get('title')), '')

            try:

                if self._recently_imported_album(album_id):

                    report['skipped'].append({'album': album_id,

                                              'title': title,

                                              'reason': 'already imported successfully - skipping re-download'})

                    report['imported'].append({'album': album_id, 'title': title,

                                              'baseline_missing': 0,

                                              'engine': 'blissful',

                                              'already_imported': True})

                    if apply:
                        self._remove_stale_queue_records(
                            client, records, report, album_id, title,
                            kind=CLEANUP)

                    continue

                baseline, baseline_missing = baseline_cache[album_id]

                if baseline_missing == 0:
                    # Lidarr already has every track: the torrent is only
                    # stuck in its queue. Remove it without re-downloading.
                    report['skipped'].append({
                        'album': album_id, 'title': title,
                        'reason': 'already imported in Lidarr - no missing tracks',
                        'ids': [record.get('id') for record in records],
                    })
                    if apply:
                        self._remove_stale_queue_records(
                            client, records, report, album_id, title)
                    continue


                if progress_hook is None:

                    progress_hook, progress_state = self._aggregate_progress_callback(

                        self, job_progress, index, total_albums,

                        grand_total_tracks or 1, '', title,

                        kind='cleanup',

                    )



                if not apply:

                    report['searched'].append({

                        'album': album_id,

                        'title': title,

                        'baseline_missing': baseline_missing,

                        'note': 'dry run - no command posted',

                    })

                    continue



                gap = {}
                if self._prefer_gapfill():

                    # Stale items are stuck precisely because Lidarr search

                    # failed; use Blissful's own yt-dlp bridge instead.

                    self._set_active(kind=CLEANUP,
                                     phase='gap-filling with Blissful',
                                     album=album_id,
                                     searched=len(report['searched']))

                    try:

                        gap = self._gapfill_album(

                            album_id, apply=True, source='stale-cleanup', kind=CLEANUP,

                            progress_hook=progress_hook,

                            parent_id=cleanup_job_id,

                        ) or {}

                    except Exception as exc:

                        gap = {'status': 'failed', 'reason': self._safe_error(exc)}

                    status = _lower(str(gap.get('status') or ''))

                    report['searched'].append({

                        'album': album_id,

                        'title': title,

                        'baseline_missing': baseline_missing,

                        'engine': 'blissful',

                        'status': status,

                        'reason': str(gap.get('reason') or '')[:200],

                    })

                    if status not in ('succeeded', 'success'):

                        reason = str(gap.get('reason') or 'gap-fill did not succeed')

                        report['skipped'].append({

                            'album': album_id, 'title': title,

                            'reason': reason[:200],

                            'ids': [record.get('id') for record in records],

                        })

                        if status != 'skipped':

                            report['errors'].append(reason[:300])

                            report['kept'].extend(record.get('id')

                                                  for record in records)

                        continue

                else:

                    try:

                        response = client.post_command('AlbumSearch',

                                                       albumIds=[int(album_id)])

                    except Exception as exc:

                        report['errors'].append(self._safe_error(exc))

                        report['skipped'].append({'album': album_id,

                                                  'reason': 'AlbumSearch failed'})

                        continue

                    command_id = ((response or {}).get('id')

                                  if isinstance(response, dict) else None)

                    if not command_id:

                        report['errors'].append(

                            'AlbumSearch returned no command id for album %s' % album_id)

                        report['skipped'].append({'album': album_id,

                                                  'reason': 'no command id'})

                        continue

                    report['searched'].append({

                        'album': album_id,

                        'title': title,

                        'baseline_missing': baseline_missing,

                        'engine': 'lidarr',

                        'command_id': command_id,

                    })

                    self._set_active(kind=CLEANUP,
                                     phase='waiting for import', album=album_id,
                                     searched=len(report['searched']))



                    command = self._poll_command(client, command_id)

                    status = _lower(command.get('status'))

                    if status and status not in _COMMAND_OK:

                        report['errors'].append(

                            'AlbumSearch command %s status %s' % (command_id, status))

                        report['kept'].extend(record.get('id') for record in records)

                        continue



                    imported, error = self._wait_for_import(client, album_id, wait_s)

                    if not imported:

                        if error:

                            report['errors'].append(error)

                        report['kept'].extend(record.get('id') for record in records)

                        continue



                report['imported'].append({

                    'album': album_id,

                    'title': title,

                    'baseline_missing': baseline_missing,

                    'engine': 'blissful' if self._prefer_gapfill() else 'lidarr',

                })


                if apply:
                    self._remove_stale_queue_records(
                        client, records, report, album_id, title,
                        kind=CLEANUP)

            except Exception as exc:

                # Never let one bad album abort the whole cleanup run.

                report['errors'].append(self._safe_error(exc))

                report['skipped'].append({'album': album_id,

                                          'reason': 'unexpected error'})



        report['counts'] = {key: len(report[key]) for key in

                            ('scanned', 'searched', 'imported', 'deleted',

                             'kept', 'skipped', 'errors')}

        self._finish_active('completed' if not report['errors'] else 'completed with errors',
                            kind=CLEANUP)

        if cleanup_job_id:

            counts = report.get('counts') or {}

            cleanup_reason = ('; '.join(report['errors'][:2])[:200]

                              if report.get('errors') else None)

            cleanup_result = {'command': 'stale-cleanup',

                              'imported': counts.get('imported', 0),

                              'deleted': counts.get('deleted', 0),

                              'kept': counts.get('kept', 0),

                              'skipped': counts.get('skipped', 0)}

            self._finish_job(cleanup_job_id, job_progress,

                             not bool(report.get('errors')), bool(report.get('errors')),

                             cleanup_reason, cleanup_result, kind=CLEANUP)

        return report



    def wake_retry_dispatcher(self):

        """Wake the scheduler so queued top-level retries start now."""

        self._retry_wake.set()


    def _process_due_retries(self):

        """Start one due top-level search/cleanup retry, if no run is active."""

        if self.job_manager is None:

            return

        # A run of the other kind may be active; only this kind's slot matters.

        now = time.time()

        for job in self.job_manager.list_jobs(limit=200):

            if job.get('status') != 'pending' or \
                    job.get('kind') not in ('search', 'cleanup'):

                continue

            if self._coordinator.is_locked(job['kind']):
                continue

            due = job.get('next_attempt_at')

            # A manual retry (or a legacy record) has no due timestamp;
            # treat it as due instead of leaving it pending forever.

            if isinstance(due, (int, float)) and due > now:

                continue

            attempts = int(job.get('attempts', 0) or 0)
            if attempts >= MAX_JOB_ATTEMPTS:
                self.job_manager.update_job(
                    job['id'], status='failed',
                    failure_reason='retry attempt limit reached (5)')
                self.job_manager.append_log(
                    job['id'], 'retry limit reached', attempts=attempts)
                continue

            payload = job.get('payload') or {}

            claimed = self.job_manager.update_job(

                job['id'], status='running', next_attempt_at=None)

            if not claimed:

                continue

            current = self.job_manager.get_job(job['id'])

            if not current or current.get('status') == 'cancelled':

                continue

            try:

                if job.get('kind') == 'search':

                    result = self.search(album_ids=payload.get('album_ids'),

                                         apply=bool(payload.get('apply', False)),

                                         retry_job_id=job['id'])

                else:

                    result = self.cleanup_stale(record_ids=payload.get('record_ids'),

                                               apply=bool(payload.get('apply', False)),

                                               wait_minutes=payload.get('wait_minutes', 10),

                                               retry_job_id=job['id'])

                if isinstance(result, dict) and result.get('already_running'):

                    self.job_manager.update_job(

                        job['id'], status='pending',

                        next_attempt_at=time.time() + 30)

                    logger.info('Wanted retry %s deferred: another run is active',

                                job['id'])

            except Exception as exc:

                logger.warning('Wanted retry %s failed: %s', job['id'], exc)

                self.job_manager.schedule_retry(job['id'], str(exc))

            return

    # ---------------------------------------------------------------- scheduler

    def _interval_hours(self):

        try:

            value = float(self._config().get('stale_cleanup_interval_hours', 6) or 6)

        except (TypeError, ValueError):

            value = 6.0

        return max(0.01, value)



    def start_scheduler(self, poll_seconds=30):

        """Start a daemon thread that runs cleanup at most once per interval."""

        try:

            poll = max(0.1, float(poll_seconds))

        except (TypeError, ValueError):

            poll = 30.0



        stop_event = self._stop_event or threading.Event()

        self._stop_event = stop_event

        stop_event.clear()

        self._last_scheduled = max(self._last_scheduled, time.time())



        def loop():

            while not stop_event.is_set():

                self._retry_wake.wait(poll)

                self._retry_wake.clear()

                try:

                    self._process_due_retries()

                    if self._config().get('stale_cleanup_enabled') is False:

                        continue

                    now = time.time()

                    if now - self._last_scheduled < self._interval_hours() * 3600:

                        continue

                    self._last_scheduled = now

                    self.run_scheduled(apply=True)

                except Exception:

                    # A scheduler tick must never kill the thread.

                    continue



        thread = threading.Thread(target=loop, name='wanted-search-scheduler',

                                  daemon=True)

        thread.start()

        self._scheduler_thread = thread

        return thread



    def stop_scheduler(self):

        """Signal the scheduler thread to stop and wait briefly for it."""

        if self._stop_event is not None:

            self._stop_event.set()

        thread = self._scheduler_thread

        if (thread is not None and thread.is_alive()

                and thread is not threading.current_thread()):

            thread.join(timeout=2.0)

        self._scheduler_thread = None

        return True



    def run_scheduled(self, apply=True) -> dict:

        """Run stale cleanup and return a summary of this invocation."""

        if self._config().get('stale_cleanup_enabled') is False:

            report = self._empty_cleanup_report(False)

            report.update(success=True, noop=True, disabled=True,

                          reason='Stale cleanup is disabled')

            return report



        report = self.cleanup_stale(apply=bool(apply))

        if report.get('already_running'):

            return report

        report['last_run'] = {

            'timestamp': time.strftime('%Y-%m-%dT%H:%M:%S'),

            'applied': bool(apply),

            'scanned': len(report.get('scanned') or []),

            'searched': len(report.get('searched') or []),

            'imported': len(report.get('imported') or []),

            'deleted': len(report.get('deleted') or []),

            'kept': len(report.get('kept') or []),

            'skipped': len(report.get('skipped') or []),

            'errors': len(report.get('errors') or []),

        }

        return report

