import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

from drive_downloader.errors import AppError
from drive_downloader.media_catalog import MediaFormat, MediaItem
from drive_downloader.media_discovery import MediaDiscoveryError
from drive_downloader.media_drafts import MediaDraftStore
from drive_downloader.media_service import MediaBackend, MediaService
from drive_downloader.storage import Database


class MediaServiceTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.db = Database(Path(self.temp.name) / 'tasks.db')
        self.store = MediaDraftStore(self.db)
        self.stop = threading.Event()
        self.service = MediaService(self.store, self.stop, MediaBackend(Path('/trusted/backend.whl')))
        self.item = MediaItem('HTML5MediaEmbed', 'clip', 'Clip', (
            MediaFormat('muxed', 'mp4', 'https', video_codec='avc1', audio_codec='aac'),))

    def tearDown(self):
        self.service.close()
        self.db.close()
        self.temp.cleanup()

    def test_disabled_backend_reports_unavailable_without_discovery(self):
        service = MediaService(self.store, self.stop)
        with patch('drive_downloader.media_service.discover') as discover:
            with self.assertRaises(AppError) as caught:
                service.preview('https://example.org/video')
        self.assertEqual(caught.exception.code, 'media_unavailable')
        discover.assert_not_called()
        self.assertEqual(self.store.list(), [])
        service.close()

    def test_preview_discovers_and_persists_public_catalog(self):
        with patch('drive_downloader.media_service.discover', return_value=self.item) as discover:
            draft = self.service.preview('https://example.org/video?secret=page')
        discover.assert_called_once()
        self.assertEqual(self.service.get(draft['id']), draft)
        self.assertEqual(draft['catalog']['title'], 'Clip')
        self.assertEqual(draft['revision'], 1)
        self.assertEqual(self.db.rows('SELECT count(*) AS n FROM jobs')[0]['n'], 0)
        self.assertEqual(self.db.rows('SELECT count(*) AS n FROM files')[0]['n'], 0)

    def test_refresh_rejects_stale_revision_before_discovery(self):
        draft = self.store.create('https://example.org/video', self.item)
        with patch('drive_downloader.media_service.discover') as discover:
            with self.assertRaises(AppError) as caught:
                self.service.refresh(draft['id'], 2)
        self.assertEqual(caught.exception.code, 'media_conflict')
        discover.assert_not_called()
        self.assertEqual(self.store.get(draft['id'])['revision'], 1)

    def test_select_validates_and_saves_choice(self):
        draft = self.store.create('https://example.org/video', self.item)
        selection = {'schema_version': 1, 'extractor': 'HTML5MediaEmbed', 'media_id': 'clip',
                     'mode': 'original', 'format_ids': ['muxed']}
        saved = self.service.select(draft['id'], selection, 1)
        self.assertEqual(saved['revision'], 2)
        self.assertEqual(saved['status'], 'selected')
        invalid = dict(selection, format_ids=['missing'])
        with self.assertRaises(AppError) as caught:
            self.service.select(draft['id'], invalid, 2)
        self.assertEqual(caught.exception.code, 'media_format_missing')
        self.assertEqual(self.store.get(draft['id']), saved)

    def test_cancel_during_discovery_prevents_save(self):
        entered, release = threading.Event(), threading.Event()
        result = []

        def discovery(*args, **kwargs):
            entered.set()
            release.wait(3)
            return self.item

        with patch('drive_downloader.media_service.discover', side_effect=discovery):
            thread = threading.Thread(target=lambda: self._capture(result, lambda: self.service.preview('https://example.org/video')))
            thread.start()
            self.assertTrue(entered.wait(2))
            self.assertEqual(self.service.cancel(), {'cancellation_requested': True})
            release.set()
            thread.join(3)
        self.assertFalse(thread.is_alive())
        self.assertEqual(result[0].code, 'media_cancelled')
        self.assertEqual(self.store.list(), [])

    def test_overlapping_discovery_is_rejected_as_busy(self):
        entered, release = threading.Event(), threading.Event()
        result = []

        def discovery(*args, **kwargs):
            entered.set()
            release.wait(3)
            return self.item

        with patch('drive_downloader.media_service.discover', side_effect=discovery):
            thread = threading.Thread(target=lambda: self._capture(result, lambda: self.service.preview('https://example.org/first')))
            thread.start()
            self.assertTrue(entered.wait(2))
            with self.assertRaises(AppError) as caught:
                self.service.preview('https://example.org/second')
            self.assertEqual(caught.exception.code, 'media_busy')
            release.set()
            thread.join(3)
        self.assertFalse(thread.is_alive())
        self.assertEqual(len(self.store.list()), 1)

    def test_close_waits_for_discovery_and_cancellation_prevents_database_write(self):
        entered, release, closed = threading.Event(), threading.Event(), threading.Event()
        result = []

        def discovery(*args, **kwargs):
            entered.set()
            release.wait(3)
            return self.item

        with patch('drive_downloader.media_service.discover', side_effect=discovery):
            worker = threading.Thread(target=lambda: self._capture(result, lambda: self.service.preview('https://example.org/video')))
            worker.start()
            self.assertTrue(entered.wait(2))
            closer = threading.Thread(target=lambda: (self.service.close(), closed.set()))
            closer.start()
            self.assertFalse(closed.wait(.05))
            release.set()
            worker.join(3)
            closer.join(3)
        self.assertFalse(worker.is_alive())
        self.assertFalse(closer.is_alive())
        self.assertTrue(closed.is_set())
        self.assertEqual(result[0].code, 'media_cancelled')
        self.assertEqual(self.store.list(), [])
        self.assertEqual(self.db.rows('SELECT count(*) AS n FROM media_drafts')[0]['n'], 0)

    def test_discovery_errors_become_safe_app_errors(self):
        secret = 'PRIVATE_DIAGNOSTIC_SECRET'
        with patch('drive_downloader.media_service.discover', side_effect=MediaDiscoveryError(secret)):
            with self.assertRaises(AppError) as caught:
                self.service.preview('https://example.org/video?secret=SOURCE_TOKEN')
        self.assertEqual(caught.exception.code, 'media_failed')
        self.assertNotIn(secret, str(caught.exception))
        self.assertNotIn('SOURCE_TOKEN', str(caught.exception))
        self.assertEqual(self.store.list(), [])

    @staticmethod
    def _capture(results, operation):
        try:
            results.append(operation())
        except AppError as exc:
            results.append(exc)


if __name__ == '__main__':
    unittest.main()
