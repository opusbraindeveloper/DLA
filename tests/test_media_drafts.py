import json
from pathlib import Path
import tempfile
import threading
import unittest

from drive_downloader.engine import Engine
from drive_downloader.media_catalog import MediaCatalogError, MediaFormat, MediaItem, MediaSelection
from drive_downloader.media_drafts import MediaDraftError, MediaDraftStore
from drive_downloader.storage import Database


class MediaDraftTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.path = Path(self.temp.name) / 'tasks.db'
        self.db = Database(self.path)
        self.store = MediaDraftStore(self.db)
        self.item = MediaItem('HTML5MediaEmbed', 'clip', 'Clip', (
            MediaFormat('video', 'mp4', 'https', video_codec='avc1', audio_codec='none'),
            MediaFormat('audio', 'm4a', 'https', video_codec='none', audio_codec='aac')))
        self.selection = MediaSelection('HTML5MediaEmbed', 'clip', 'combined', ('video', 'audio'))

    def tearDown(self):
        self.db.close()
        self.temp.cleanup()

    def create(self):
        return self.store.create('https://example.org/page?access=PRIVATE_PAGE', self.item)

    def test_youtube_preview_reuses_only_its_own_draft_and_invalidates_old_revision(self):
        saved = self.create()
        first = self.store.replace_youtube_preview('https://www.youtube.com/watch?v=abcdefghijk', self.item)
        selected = self.store.select(first['id'], self.selection, expected_revision=first['revision'])
        second = self.store.replace_youtube_preview('https://www.youtube.com/watch?v=ABCDEFGHIJK', self.item)
        self.assertEqual(second['id'], first['id'])
        self.assertEqual(second['revision'], selected['revision'] + 1)
        self.assertIsNone(second['selection'])
        self.assertNotEqual(first['source_fingerprint'], second['source_fingerprint'])
        self.assertEqual(self.store.get(saved['id']), saved)
        with self.assertRaises(MediaDraftError) as error:
            self.store.select(first['id'], self.selection, expected_revision=selected['revision'])
        self.assertEqual(error.exception.code, 'media_draft_conflict')

    def test_selection_survives_database_reopen_without_scheduler_rows(self):
        draft = self.create()
        selected = self.store.select(draft['id'], self.selection, expected_revision=1)
        self.assertEqual(selected['status'], 'selected')
        self.db.close()
        self.db = Database(self.path)
        self.store = MediaDraftStore(self.db)
        restored = self.store.get(draft['id'])
        self.assertEqual(restored, selected)
        self.assertEqual(self.db.rows('SELECT count(*) n FROM jobs')[0]['n'], 0)
        self.assertEqual(self.db.rows('SELECT count(*) n FROM files')[0]['n'], 0)
        self.assertEqual(self.db.rows('PRAGMA user_version')[0]['user_version'], 4)

    def test_source_private_but_available_for_rediscovery_and_transfer_fields_absent(self):
        raw = {'extractor_key': 'Generic', 'id': 'clip', 'title': 'Clip', 'formats': [
            {'format_id': '0', 'ext': 'mp4', 'protocol': 'https', 'url': 'https://example.org/?TRANSFER_SECRET',
             'http_headers': {'Cookie': 'COOKIE_SECRET'}}]}
        item = MediaItem.from_extractor(raw)
        draft = self.store.create('https://example.org/?PRIVATE_PAGE', item)
        public = json.dumps([draft, self.store.get(draft['id']), self.store.list()])
        self.assertNotIn('PRIVATE_PAGE', public)
        self.assertNotIn('TRANSFER_SECRET', public)
        self.assertNotIn('COOKIE_SECRET', public)
        row = self.db.rows('SELECT * FROM media_drafts')[0]
        self.assertNotIn('TRANSFER_SECRET', json.dumps(row))
        self.assertNotIn('COOKIE_SECRET', json.dumps(row))
        self.assertEqual(self.store.source_for_rediscovery(draft['id']), 'https://example.org/?PRIVATE_PAGE')

    def test_catalog_refresh_preserves_invalidated_choice_and_requires_review(self):
        draft = self.create()
        self.store.select(draft['id'], self.selection, expected_revision=1)
        changed = MediaItem('HTML5MediaEmbed', 'clip', 'Clip', (self.item.formats[0],))
        refreshed = self.store.refresh(draft['id'], changed, expected_revision=2)
        self.assertEqual(refreshed['status'], 'needs_review')
        self.assertEqual(refreshed['diagnostic_code'], 'media_selection_format_unavailable')
        self.assertEqual(refreshed['selection'], self.selection.to_dict())
        self.assertEqual(self.store.get(draft['id']), refreshed)
        fixed = self.store.select(draft['id'], MediaSelection('HTML5MediaEmbed', 'clip', 'video', ('video',)), expected_revision=3)
        self.assertEqual(fixed['status'], 'selected')
        self.assertIsNone(fixed['diagnostic_code'])

    def test_source_identity_refresh_invalidates_selection_without_silent_rebinding(self):
        draft = self.create()
        self.store.select(draft['id'], self.selection, expected_revision=1)
        changed = MediaItem('HTML5MediaEmbed', 'other', 'Different', self.item.formats)
        refreshed = self.store.refresh(draft['id'], changed, expected_revision=2)
        self.assertEqual(refreshed['status'], 'needs_review')
        self.assertEqual(refreshed['diagnostic_code'], 'media_selection_source_changed')

    def test_stale_edit_and_delete_fail_without_losing_latest_choice(self):
        draft = self.create()
        saved = self.store.select(draft['id'], self.selection, expected_revision=1)
        for operation in (lambda: self.store.refresh(draft['id'], self.item, expected_revision=1),
                          lambda: self.store.remove(draft['id'], expected_revision=1),
                          lambda: self.store.select(draft['id'], self.selection, expected_revision=1)):
            with self.assertRaises(MediaDraftError) as caught:
                operation()
            self.assertEqual(caught.exception.code, 'media_draft_conflict')
        self.assertEqual(self.store.get(draft['id']), saved)

    def test_concurrent_edit_only_one_expected_revision_wins(self):
        draft = self.create()
        results = []
        barrier = threading.Barrier(3)
        def edit():
            barrier.wait()
            try:
                self.store.select(draft['id'], self.selection, expected_revision=1)
                results.append('saved')
            except MediaDraftError as exc:
                results.append(exc.code)
        threads = [threading.Thread(target=edit) for _ in range(2)]
        for thread in threads:
            thread.start()
        barrier.wait()
        for thread in threads:
            thread.join(timeout=5)
            self.assertFalse(thread.is_alive())
        self.assertCountEqual(results, ['saved', 'media_draft_conflict'])
        self.assertEqual(self.store.get(draft['id'])['revision'], 2)

    def test_invalid_selection_rolls_back(self):
        draft = self.create()
        invalid = MediaSelection('HTML5MediaEmbed', 'clip', 'audio', ('video',))
        with self.assertRaises(MediaCatalogError):
            self.store.select(draft['id'], invalid, expected_revision=1)
        self.assertEqual(self.store.get(draft['id']), draft)

    def test_corrupt_catalog_never_turns_into_empty_default_selection(self):
        draft = self.create()
        self.db.execute('UPDATE media_drafts SET catalog=? WHERE id=?', ('SECRET invalid JSON', draft['id']))
        with self.assertRaises(MediaDraftError) as caught:
            self.store.get(draft['id'])
        self.assertEqual(str(caught.exception), 'media_draft_corrupt')

    def test_limit_remove_and_input_validation(self):
        first = None
        for _ in range(100):
            draft = self.create()
            first = first or draft
        with self.assertRaises(MediaDraftError) as caught:
            self.create()
        self.assertEqual(caught.exception.code, 'media_draft_limit')
        self.store.remove(first['id'], expected_revision=1)
        self.assertEqual(len(self.store.list()), 99)
        with self.assertRaises(MediaDraftError):
            self.store.get(first['id'])
        with self.assertRaises(MediaDraftError):
            self.store.get("' OR 1=1 --")
        with self.assertRaises(MediaDraftError):
            self.store.refresh(draft['id'], self.item, expected_revision=True)

    def test_engine_exposes_persisted_drafts_but_does_not_schedule_them(self):
        draft = self.create()
        self.store.select(draft['id'], self.selection, expected_revision=1)
        self.db.close()
        engine = Engine(self.path)
        try:
            self.assertEqual(engine.media_drafts.get(draft['id'])['status'], 'selected')
            self.assertEqual(engine.jobs(), [])
            self.assertEqual(engine.indexing, set())
            self.assertEqual(engine.active, {})
        finally:
            engine.close()
            self.db = Database(self.path)
