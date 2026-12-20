"""Scheduler and retry dispatch for wanted search and stale cleanup."""

import logging
import threading
import time

from extend.domain import CLEANUP, SEARCH
from extend.job_manager import MAX_JOB_ATTEMPTS

logger = logging.getLogger(__name__)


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


def run_scheduled(self, apply=True):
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
