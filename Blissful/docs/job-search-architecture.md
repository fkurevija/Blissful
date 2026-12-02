# Blissful Job & Search Tracking Architecture

## 1. System Context

Blissful is a single-process Flask microservice (Python) running in Docker. It
coordinates Lidarr "wanted"/missing album searches and falls back to its own
yt-dlp gap-fill engine when Lidarr cannot source an album. Two concerns share
one process:

| Concern | Owner | State persistence |
|---------|-------|-------------------|
| Wanted search / stale cleanup | `WantedSearchService` (`extend/wanted_search.py`) | In-memory `RunCoordinator` + persistent `JobManager` jobs |
| Album download (gap-fill) | `FailedImports` / `AlbumManager` (`extend/failed_imports.py`) | `JobManager` jobs (kind=`album`) |

All job state is persisted to `config/jobs.json` (JSON). Coordinator state is
in-memory only (lost on restart).

---

## 2. Job Data Structure (`JobManager`)

### 2.1 Job record schema

Every job is a JSON object stored in `self.jobs` (a list) in
`extend/job_manager.py`:

| Field | Type | Owner | Meaning |
|-------|------|-------|---------|
| `id` | `str` (UUID hex) | JobManager | Unique job identifier |
| `_instance_id` | `str` | JobManager | Process instance ID; prevents reviving jobs from a previous process restart |
| `kind` | `str` | Caller | `search` / `cleanup` / `album` |
| `status` | `str` | JobManager / service | `pending` / `running` / `succeeded` / `failed` / `cancelled` |
| `dedupe_key` | `str` | Caller | Collapses duplicate enqueues for the same album |
| `payload` | `dict` | Caller | Free-form input (tracks, album_id, mode, apply, etc.) |
| `album_id` | `str\|int\|None` | Derived from payload | Album identifier for dedupe and display |
| `track_id` | `str\|int\|None` | Derived from payload | Track identifier |
| `source` | `str` | Derived from payload | Where the job originated (`manual`, `wanted-search`, etc.) |
| `failure_reason` | `str\|None` | JobManager / service | Error message on failure |
| `attempts` | `int` | JobManager | Retry attempt counter |
| `result` | `dict\|None` | `_process` | Final result: successful, failed, total_tracks, completed_tracks, rounds, cancelled, failures |
| `log` | `list[dict]` | `append_log` | Timestamped log entries |
| `parent_id` | `str\|None` | Caller | Links child album jobs to a parent search/cleanup run |
| `progress_total` | `int` | `enqueue` | `len(payload.get('tracks') or [])` — used as fallback total_tracks for album jobs |
| `created_at` / `started_at` / `finished_at` / `updated_at` | `str` (ISO) | JobManager | Timestamps |
| `next_attempt_at` | `float\|None` | `_process` | Epoch time for retry scheduling |
| `progress` | `dict\|None` | `update_job` / `_mirror_child_progress_locked` | Live progress: phase, completed_tracks, current_track, total_tracks, download_* |

### 2.2 Job kinds

| Kind | Managed by worker? | Creator | Purpose |
|------|-------------------|---------|---------|
| `search` | No (external service) | `WantedSearchService._search_impl` | Top-level wanted search run; spawns child `album` jobs via `_gapfill_album` |
| `cleanup` | No (external service) | `WantedSearchService._cleanup_impl` | Top-level stale-cleanup run |
| `album` | Yes (worker thread) | `FailedImports.gapfill_album` → `JobManager.enqueue` | Per-album download/retry job |

`managed_kinds = {'album', 'cleanup'}` — only these are pulled from the queue
by the built-in worker. `search` jobs are updated externally via
`JobManager.update_job()` by `WantedSearchService`.

---

## 3. Run/State Coordination (`RunCoordinator`)

### 3.1 Purpose

Single owner for run-scoped state of wanted-search and stale-cleanup runs.
Replaces four previously-divergent state holders (JobManager records, service's
active dict, per-kind locks/cancel events/job-id sets, DownloadManager's
thread-local progress context).

### 3.2 State holders

| Holder | Type | Scope |
|--------|------|-------|
| `_run_locks` | `dict[str, threading.Lock]` | One lock per run kind (search/cleanup) — single-flight admission |
| `_cancel_events` | `dict[str, threading.Event]` | One cancel event per kind |
| `_states` | `dict[str, RunState\|None]` | One active `RunState` per kind |
| `_last_kind` | `str\|None` | Last kind that had state updated |
| `_last_activity` | `dict\|None` | Snapshot of last finished run (served by `/api/wanted/status` as `last_activity`) |

### 3.3 RunState schema

| Field | Type | Default | Meaning |
|-------|------|---------|---------|
| `kind` | `str` | — | `search` or `cleanup` |
| `phase` | `str` | `'starting'` | Human-readable phase |
| `status` | `str\|None` | `None` | Terminal status when finished |
| `started_at` | `float\|None` | `None` | Epoch seconds |
| `finished_at` | `float\|None` | `None` | Epoch seconds |
| `updated_at` | `float` | `time.time()` | Last mutation |
| `cancel_requested` | `bool` | `False` | User cancellation |
| `run_job_id` | `str\|None` | `None` | Linked JobManager job id |
| `job_ids` | `set[str]` | `set()` | Child job ids belonging to this run |
| `data` | `dict` | `{}` | Free-form (includes `total_tracks`, `completed_tracks`, `current_track`, `command_status`, etc.) |

### 3.4 Key methods

- `begin(kind, **updates)` — Claims the kind's single-flight lock; returns `None` if busy.
- `update(kind, **updates)` — Merges updates into the RunState; returns a snapshot dict.
- `finish(kind, status)` — Sets terminal status, clears `_states[kind]`, stores snapshot in `_last_activity`.
- `get(kind)` / `get_all()` / `get_last_activity()` — Read snapshots for the UI (`/api/wanted/status`).

**Fragility:** `finish()` clears `_states[kind] = None` *after* snapshotting. If a
poll reads between `finish()` clearing state and the UI refreshing, `get_active()`
returns `null` even though `last_activity` has the terminal snapshot. This is the
root cause of the "toast stuck on working" bug fixed in commit `06be1e5`.

---

## 4. Search Flow (`_search_impl`)

### 4.1 Entry point

`WantedSearchService.search(mode, album_ids, apply)` → `_search_impl()`.

### 4.2 Steps

1. **Build wanted list** — `get_wanted()` paginates `/api/v1/wanted/missing` from Lidarr, deduplicates by `id`, normalizes each record into `{id, albumId, artistId, artist, title, albumType, secondaryTypes, releaseDate, missing, monitored, label}`.

2. **Enqueue search job** — `job_manager.enqueue('search', {...}, dedupe_key='wanted-search-run-<time.time()>')`. Note: `dedupe_key` uses `time.time()` so it is **never** deduplicated (different every call).

3. **Post Lidarr command** — `client.post_command('AlbumSearch', albumIds=ids)` or `MissingAlbumSearch()`.

4. **Poll Lidarr command** — `_poll_command()` polls `client.get_command(command_id)` every 2s until terminal or 30-minute timeout (`lidarr_command_timeout_minutes`, default 30). Progress updates via local `progress()` helper (line 1190) — **this helper does NOT pass `total_tracks`**.

5. **Post-search re-check** — Re-fetch `get_wanted()` into `post_search_ids`. Albums that disappeared were handled by Lidarr (results found) and are skipped for Blissful backfill (fix commit `dc53c16`).

6. **Per-album gap-fill** — For each remaining album, call `_gapfill_album(aid, apply=True, source='wanted-search-fallback', kind=SEARCH, progress_hook=aggregate_callback, parent_id=search_job.id)`.

7. **Aggregate progress callback** — `_aggregate_progress_callback()` computes cumulative `current_tracks` across albums, sets `total_tracks = grand_total_tracks`, calls `_set_active()` (coordinator/toast) and `job_progress()` (JobManager).

8. **Finish** — `_finish_job()` writes terminal status and result to the JobManager job.

### 4.3 Progress total bug (fixed in commit `dff9dee`)

**Root cause:** The local `progress()` helper (line 1190) calls
`job_progress(progress={'phase': phase, **details})` **without** `total_tracks`.
It is called at:
- Line 1200: `progress('Lidarr search queued', ...)` — before `grand_total_tracks` exists
- Line 1220: `progress('Lidarr search finished', ...)` — before `grand_total_tracks` exists
- Line 1240: `progress('checking Lidarr results', ...)` — before `grand_total_tracks` exists
- Line 1359: `progress('search finished', ...)` — **after** `grand_total_tracks` is computed at lines 1263-1272

Line 1359 overwrites `job['progress']` without `total_tracks`. Then
`_mirror_child_progress_locked()` recomputes `total = max(0, sum(children_total_tracks))`
= sum of per-album pending tracks (e.g. 90), instead of the grand total (789).

**Fix:** Pass `total_tracks=grand_total_tracks or 1` on line 1359.

**Why the toast was right but the table was wrong:** The toast reads from
`RunCoordinator._set_active()` (in-memory), which the aggregate callback
correctly populates with `total_tracks`. The job table reads from
`JobManager` jobs (persisted), which was overwritten by the local `progress()`
call without `total_tracks`.

---

## 5. Child Album Jobs

### 5.1 Creation

Each album processed by `_search_impl` calls `_gapfill_album()` in
`extend/failed_imports.py`. Internally it calls `JobManager.enqueue('album',
payload, parent_id=search_job.id)` where `payload` includes:

- `artist`, `album`, `tracks` (pending tracks), `target_path`, `source`, `album_id`

### 5.2 Job record for album kind

| Field | Source |
|-------|--------|
| `progress_total` | `len(payload.get('tracks') or [])` — set in `enqueue()` line 120 |
| `payload.pending_tracks` | Set on retry (line 665) |
| `payload.resume_state` | Set on retry (line 666) |

### 5.3 Progress tracking

The album download worker calls `_process(job)`:
- `total_tracks = int(job.get('progress_total') or 0) or len(tracks)` (line 567)
- Progress updates via `on_progress=lambda **details: self.update_job(job['id'], progress=self._with_download_snapshot(job['id'], details))` (line 572-573)
- `_with_download_snapshot` merges download_manager snapshots (source, status, attempts, pending, candidate_index, candidate_total)

### 5.4 Child → parent progress mirroring

`_mirror_child_progress_locked(job)` (line 445):
- Called whenever any job is updated via `update_job()`
- For child album jobs: finds parent via `job.get('parent_id')`, sums children's `completed_tracks` and `total_tracks`
- Sets parent's `completed_tracks` = sum of children's completed
- Sets parent's `total_tracks` = max(parent's existing `total_tracks`, sum of children's `total_tracks`)

**Fragility:** If parent's `total_tracks` was overwritten to 0 by a local `progress()` call
without `total_tracks` (as happened on line 1359), then `max(0, sum_children)` =
`sum_children`, losing the grand total.

---

## 6. Retry Logic

### 6.1 Per-album retry (within `_process`)

When `download_album()` returns `pending_tracks` (some tracks unresolved):
- If `rounds >= MAX_RETRY_ROUNDS (5)`: status = `failed`, `cap_rounds = True`
- Else: status = `pending`, `next_attempt_at = now + retry_delay(rounds)`
- Payload is updated with `pending_tracks` and `resume_state` for the next round

### 6.2 Job-level retry (`schedule_retry`)

Called from `_process()` line 689 when `status == 'failed' and not cap_rounds and kind in managed_kinds`.

### 6.3 Retry delay

`retry_delay(attempts)` — exponential backoff (line 244-253).

### 6.4 MAX constants

| Constant | Value | Location |
|----------|-------|----------|
| `MAX_RETRY_ROUNDS` | 5 | `job_manager.py:24` |
| `MAX_JOB_ATTEMPTS` | 5 | `job_manager.py:25` |
| `RETRY_BASE_SECONDS` | 30.0 | `job_manager.py:22` |
| `RETRY_MAX_SECONDS` | 300.0 | `job_manager.py:23` |

---

## 7. State Ownership Summary

| State | Owner | Persisted? | Shared with UI? |
|-------|-------|------------|-----------------|
| Job records (`id`, `status`, `progress`, `result`, `log`) | `JobManager` | Yes (`jobs.json`) | Yes (job table, details pane) |
| Run state (`phase`, `status`, `total_tracks`, `completed_tracks`) | `RunCoordinator` | No (in-memory) | Yes (`/api/wanted/status` → toast, progress bar) |
| Cancel events / run locks | `RunCoordinator` | No | No |
| Dedupe keys | `JobManager` | Yes | No |
| Download progress (source, attempts, candidate_index) | `DownloadManager` | No | Merged into job progress on read |

**Key fragility:** Two sources of truth for `total_tracks` and `completed_tracks`:
1. `RunCoordinator` state (in-memory, served by `/api/wanted/status`)
2. `JobManager.job.progress` (persisted, served by job table/details)

When they diverge (as in the 70/90 vs 70/789 bug), the UI shows inconsistent numbers.

---

## 8. Known Fragility Points

| # | Location | Issue | Impact |
|---|----------|-------|--------|
| 1 | `wanted_search.py:1190` | Local `progress()` omits `total_tracks` | Job table total overwritten by children sum |
| 2 | `wanted_search.py:1359` | `'search finished'` progress call loses `total_tracks` | Same as #1 (fixed in `dff9dee`) |
| 3 | `run_coordinator.py:131` | `finish()` clears `_states[kind]` after snapshot | Toast can briefly show `null` active after completion |
| 4 | `job_manager.py:120` | `progress_total = len(tracks)` — per-album only | Children's total_tracks don't include skipped albums |
| 5 | `job_manager.py:465-469` | `_mirror_child_progress_locked` uses `max(parent, children)` | If parent total was wiped, falls back to children sum |
| 6 | `wanted_search.py:1121` | `dedupe_key='wanted-search-run-' + time.time()` — never dedupes | Duplicate search runs possible |
| 7 | `wanted_search.py:1376` | `_poll_command` timeout = 30 min default | Stuck Lidarr commands block search for 30 minutes |

---

## 9. Recommended Design Improvements

1. **Single source of truth for `total_tracks`:** Store `total_tracks` on the JobManager job record itself (separate from the mutable `progress` dict), so local `progress()` calls can't accidentally overwrite it.

2. **Make `_mirror_child_progress_locked` preserve parent total:** Only update parent's `total_tracks` if children's sum > parent's existing total, AND parent's total was not explicitly set by the search service. Currently `max()` does this, but only if parent's progress dict still has `total_tracks`.

3. **Consistent `total_tracks` on all progress calls:** Ensure every `job_progress(progress={...})` call in `_search_impl` includes `total_tracks` when it's known.

4. **Add `total_tracks` to `enqueue()` for search jobs:** Currently `progress_total = len(payload.get('tracks') or [])` — for search jobs there's no `tracks` key, so `progress_total = 0`. The search job's `total_tracks` should be set from `grand_total_tracks`.
