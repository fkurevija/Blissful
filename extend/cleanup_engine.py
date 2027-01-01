"""Stale-torrent cleanup logic for Blissful's wanted-search service."""

import logging
import time

from extend.domain import CLEANUP
from extend.search_engine import (_lower, _record_text, _safe_label,
                                  UNHEALTHY_PATTERNS, _missing_count,
                                  _COMMAND_OK)

logger = logging.getLogger(__name__)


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


def get_stale(self):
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
    self._set_active(kind=CLEANUP, deleted=len(report['deleted']),
                         kept=len(report['kept']),
                         errors=len(report['errors']),
                         skipped=len(report['skipped']))


def _cleanup_impl(self, record_ids=None, apply=False, wait_minutes=10,
                  retry_job_id=None):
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
        raw_tracks = client.get_album_tracks(aid) or []
        # Lidarr's truth: how many tracks the album actually lacks files for.
        # This — not the cache-filtered view — decides "already imported".
        raw_missing = self._missing_count(raw_tracks)
        # Exclude permanently failed tracks from the gap-fill scope only.
        baseline = raw_tracks
        if self.failed_track_cache:
            baseline = [t for t in raw_tracks
                        if not self.failed_track_cache.is_excluded(
                            aid, str(t.get('title') or ''))]
        missing = self._missing_count(baseline)
        baseline_cache[aid] = (baseline, missing, raw_missing)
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

            baseline, baseline_missing, raw_missing = baseline_cache[album_id]
            if raw_missing == 0:
                # Lidarr already has files for every track: the torrent is
                # only stuck in its queue. Remove it without re-downloading.
                report['skipped'].append({
                    'album': album_id, 'title': title,
                    'reason': 'already imported in Lidarr - no missing tracks',
                    'ids': [record.get('id') for record in records],
                })
                if apply:
                    self._remove_stale_queue_records(
                        client, records, report, album_id, title)
                continue
            if baseline_missing == 0:
                # Every track Lidarr still lacks is permanently failed in the
                # gap-fill cache. That is NOT "already imported": the album
                # has no files (observed live: an album whose 4 tracks all
                # failed duration checks on Dec 18 read as complete on the
                # next run, and its queue entry was deleted, silently
                # untracking a missing album). Keep the entry visible for
                # human review instead.
                report['skipped'].append({
                    'album': album_id, 'title': title,
                    'reason': 'all missing tracks permanently failed - '
                              'album still missing on disk; queue entry '
                              'kept for review',
                    'ids': [record.get('id') for record in records],
                })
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
    counts = report.get('counts') or {}
    cancelled = bool(report.get('cancelled'))
    if cancelled:
        final_status = 'cancelled'
    else:
        final_status = 'completed' if not report['errors'] else 'completed with errors'

    # Flush the final counts and run flags into the active state BEFORE
    # finishing it: finish() snapshots whatever the state holds, so anything
    # not written here stays at its phase-start value (the classic "skipped:
    # 0" after a run that actually skipped albums). dry_run keeps a preview
    # run distinguishable from a real successful one everywhere the status
    # API and the job list report it; cancelled keeps an aborted run from
    # reading as 'completed'.
    self._set_active(kind=CLEANUP, phase=final_status,
                     dry_run=not apply, cancelled=cancelled,
                     **{key: counts.get(key, 0) for key in
                        ('scanned', 'searched', 'imported', 'deleted',
                         'kept', 'skipped', 'errors')})
    self._finish_active(final_status, kind=CLEANUP)

    if cleanup_job_id:
        cleanup_reason = ('; '.join(report['errors'][:2])[:200]
                          if report.get('errors') else None)
        if cancelled:
            cleanup_reason = ('run cancelled' +
                              (f'; {cleanup_reason}' if cleanup_reason else ''))
        cleanup_result = {'command': 'stale-cleanup',
                          'dry_run': not apply,
                          'cancelled': cancelled,
                          'imported': counts.get('imported', 0),
                          'deleted': counts.get('deleted', 0),
                          'kept': counts.get('kept', 0),
                          'skipped': counts.get('skipped', 0)}
        # A cancelled run must never be retried: with the cancel event set,
        # _finish_job records 'cancelled'; should the event ever be cleared,
        # failed=False keeps the run out of the retry queue and lands it as
        # an honest 'failed' instead.
        self._finish_job(cleanup_job_id, job_progress,
                         (not bool(report.get('errors'))) and not cancelled,
                         bool(report.get('errors')) and not cancelled,
                         cleanup_reason, cleanup_result, kind=CLEANUP)

    return report
