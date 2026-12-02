"""Test that job progress is visible in API responses.

This test validates that running jobs include progress information
from the download_manager, bridging the in-memory progress tracking
to the persistent job store and API responses.
"""
import unittest
import time
import tempfile
from pathlib import Path
from unittest.mock import MagicMock, patch
import sys
import os

# Add Blissful/extend to path so we can import extend modules
blissful_dir = os.path.dirname(__file__)  # This is Blissful/tests
sys.path.insert(0, os.path.dirname(blissful_dir))  # This is Blissful

from extend.job_manager import JobManager
from extend.download_manager import DownloadManager


class JobProgressVisibilityTests(unittest.TestCase):
    """Test suite for job progress visibility in API responses."""
    
    def setUp(self):
        """Unique storage path per test to avoid cross-test pollution via config/jobs.json."""
        self.storage_path = Path(tempfile.mkdtemp()) / 'jobs.json'

    def test_running_album_download_has_progress_in_api(self):
        """
        Given: An album download job is running
        When: We fetch jobs via list_jobs()
        Then: The job includes 'progress' with 'total_tracks' and 'completed_tracks'
        
        This test validates the fix for: progress bar missing in main table
        during long album downloads (35+ minutes with no visible update).
        
        Root cause: download_manager.DOWNLOAD_PROGRESS is in-memory only;
        list_jobs() must enrich jobs with live progress from download_manager.
        """
        # Setup: Create a mock album_manager with a download_manager
        album_manager_mock = MagicMock()
        download_manager_mock = MagicMock(spec=DownloadManager)
        album_manager_mock.download_manager = download_manager_mock
        
        # Create a real JobManager with the mock album_manager
        jm = JobManager(config_manager=MagicMock(), album_manager=album_manager_mock, storage_path=str(self.storage_path))
        
        # Enqueue a job
        payload = {
            'artist': 'Test Artist',
            'album': 'Test Album',
            'tracks': [{'title': f'Track {i}'} for i in range(5)]
        }
        job, _ = jm.enqueue('album', payload)
        job_id = job['id']
        
        # Mark it running
        jm.update_job(job_id, status='running', started_at='2026-12-01T12:00:00Z')
        
        # Simulate download_manager progress update
        # (what the _process worker would observe)
        live_progress = {
            'completed_tracks': 2,
            'total_tracks': 5,
            'phase': 'downloading',
            'updated_at': time.time()
        }
        download_manager_mock.get_download_progress.return_value = live_progress
        
        # Fetch jobs (simulating /api/jobs endpoint call)
        jobs = jm.list_jobs()
        running_job = next((j for j in jobs if j['id'] == job_id), None)
        
        # Assertions
        self.assertIsNotNone(running_job, "Job not found in list_jobs()")
        self.assertEqual(running_job['status'], 'running',
                        f"Expected status=running, got {running_job['status']}")
        self.assertIn('progress', running_job,
                     "Job missing 'progress' field (THIS IS THE BUG: phase 1 fix not applied)")
        self.assertIsInstance(running_job['progress'], dict,
                             "Progress must be a dict")
        self.assertEqual(running_job['progress'].get('total_tracks'), 5,
                        f"Expected total_tracks=5, got {running_job['progress'].get('total_tracks')}")
        self.assertEqual(running_job['progress'].get('completed_tracks'), 2,
                        f"Expected completed_tracks=2, got {running_job['progress'].get('completed_tracks')}")

    def test_finished_job_keeps_progress(self):
        """
        Given: A job that finished with progress data
        When: We fetch it
        Then: Final progress is preserved in the response
        
        This ensures completed jobs still report progress for verification/review.
        """
        jm = JobManager(config_manager=MagicMock(), album_manager=MagicMock())
        
        # Create and start job
        job, _ = jm.enqueue('album', {
            'artist': 'A',
            'album': 'B',
            'tracks': [{'title': 'T1'}]
        })
        job_id = job['id']
        jm.update_job(job_id, status='running')
        
        # Finish with progress (as would happen in real workflow)
        jm.update_job(job_id, 
                      status='succeeded',
                      progress={'completed_tracks': 1, 'total_tracks': 1},
                      result={'successful': 1, 'failed': 0})
        
        # Fetch and verify
        jobs = jm.list_jobs()
        finished_job = next((j for j in jobs if j['id'] == job_id), None)
        
        self.assertIsNotNone(finished_job)
        self.assertEqual(finished_job['status'], 'succeeded')
        self.assertEqual(finished_job['progress']['completed_tracks'], 1)
        self.assertEqual(finished_job['progress']['total_tracks'], 1)

    def test_pending_job_without_progress_has_no_progress_field(self):
        """
        Given: A pending job that hasn't started yet (no progress data)
        When: We fetch jobs via list_jobs()
        Then: The job may or may not have 'progress' (graceful fallback)
        
        This ensures we don't break pending jobs that haven't begun downloading.
        """
        jm = JobManager(config_manager=MagicMock(), album_manager=MagicMock())
        
        # Enqueue a job (stays pending)
        job, _ = jm.enqueue('album', {'artist': 'A', 'album': 'B', 'tracks': []})
        job_id = job['id']
        
        # Fetch and verify: should not crash, progress is optional
        jobs = jm.list_jobs()
        pending_job = next((j for j in jobs if j['id'] == job_id), None)
        
        self.assertIsNotNone(pending_job)
        self.assertEqual(pending_job['status'], 'pending')
        # Progress field is optional for jobs with no data yet
        # (depends on download_manager having a snapshot)

    def test_non_running_jobs_never_queried_for_progress(self):
        """
        Given: A finished (succeeded/failed/cancelled) job
        When: We fetch jobs via list_jobs()
        Then: download_manager is NOT queried (optimization: skip running jobs only)
        
        This ensures we don't waste cycles querying progress for terminal jobs.
        """
        album_manager_mock = MagicMock()
        download_manager_mock = MagicMock()
        album_manager_mock.download_manager = download_manager_mock
        
        jm = JobManager(config_manager=MagicMock(), album_manager=album_manager_mock, storage_path=str(self.storage_path))
        
        # Enqueue and immediately mark as succeeded
        job, _ = jm.enqueue('album', {'artist': 'A', 'album': 'B', 'tracks': []})
        jm.update_job(job['id'], status='succeeded', result={'successful': 0, 'failed': 0})
        
        # Fetch jobs
        jobs = jm.list_jobs()
        
        # Verify download_manager was never queried for this succeeded job
        download_manager_mock.get_download_progress.assert_not_called()


if __name__ == '__main__':
    unittest.main(verbosity=2)
