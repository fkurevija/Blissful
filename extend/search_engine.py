"""Search logic for wanted-album lookup and Lidarr command polling."""

import json
import logging
import time

from extend.domain import SEARCH
from extend.orchestration import coerce_ids

logger = logging.getLogger(__name__)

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


def get_wanted(self, page_size=200):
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


def _missing_count(tracks):
    """Count tracks that still lack a file."""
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


def _search_impl(self, album_ids=None, apply=False, retry_job_id=None):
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
                search_job, _duplicate = self.job_manager.enqueue(
                    'search', {
                        'mode': mode,
                        'album_ids': ids,
                        'count': len(wanted),
                        'source': 'wanted-search',
                        'apply': bool(apply),
                    },
                    dedupe_key='wanted-search-run-%s' % time.time())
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
        logger.info('building download track list: %d albums', len(wanted))

        dl_mgr = getattr(self.gapfill, 'download_manager', None)
        provider_order = dl_mgr._metadata_order() if dl_mgr else []

        grand_total_tracks = 0
        albums_processed = 0
        # Tracks already read from Lidarr in the pre-scan, keyed by album id,
        # so the main loop below never re-fetches the same album (no N+1).
        album_tracks = {}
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
                    refined = dl_mgr._refine_search_query(artist, title, album)
                except Exception:
                    refined = None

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
            album_tracks[aid] = tracks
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

            # Reuse the tracks already read for this album in the pre-scan;
            # only hit Lidarr again if cancellation cut the pre-scan short.
            tracks = album_tracks.get(aid)
            if tracks is None:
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
