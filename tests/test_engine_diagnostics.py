import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from drive_downloader.engine import Engine, TransferError
from drive_downloader.errors import AppError
from drive_downloader.provider import ProviderTemporaryError


class EngineDiagnosticsTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.base = Path(self.temp.name)
        self.engine = Engine(self.base / 'state.db')
        job = self.engine.create('https://example.com/file.bin', str(self.base))
        self.job_id = job['id']
        deadline = time.monotonic() + 5
        while self.job_id in self.engine.indexing:
            if time.monotonic() > deadline:
                self.fail('Fixture indexing timeout')
            time.sleep(.01)
        self.assertTrue(self.engine.get(self.job_id)['index_complete'])

    def tearDown(self):
        self.engine.close()
        self.temp.cleanup()

    def restart(self):
        self.engine.close()
        self.engine = Engine(self.base / 'state.db')

    def test_provider_warning_survives_restart_without_changing_raw_text(self):
        original = self.engine.jobs()[0]
        self.assertEqual(original['warning_code'], 'provider_http_transfer_warning')
        self.assertIn('HTTP', original['warning_translations']['en'])
        self.restart()
        restored = self.engine.jobs()[0]
        for key in ('warning', 'warning_code', 'warning_translations', 'completed_files', 'total_files'):
            self.assertEqual(restored[key], original[key])
        self.assertNotIn('diagnostic_rowid', restored)
        self.assertEqual(self.engine.db.rows('PRAGMA user_version')[0]['user_version'], 4)

    def test_transfer_error_persists_and_retry_clears_metadata(self):
        job = self.engine.get(self.job_id)
        file = self.engine.db.rows('SELECT * FROM files WHERE job_id=?', (self.job_id,))[0]
        self.engine.db.execute("UPDATE jobs SET state='running' WHERE id=?", (self.job_id,))
        exc = TransferError(AppError('transfer_md5_mismatch'), retry=True)
        with patch.object(self.engine, '_transfer', side_effect=exc):
            self.engine._worker(job, file)
        result = self.engine.files(self.job_id)['items'][0]
        self.assertEqual(result['state'], 'pending')
        self.assertEqual(result['error_code'], 'transfer_md5_mismatch')
        self.assertEqual(result['error_translations']['en'], 'MD5 checksum mismatch')
        self.restart()
        self.assertEqual(self.engine.files(self.job_id)['items'][0]['error_code'], 'transfer_md5_mismatch')
        self.engine.db.execute("UPDATE files SET state='failed' WHERE id=?", (file['id'],))
        self.engine.db.execute("UPDATE jobs SET state='failed' WHERE id=?", (self.job_id,))
        self.engine.action(self.job_id, 'retry')
        self.assertNotIn('error_code', self.engine.files(self.job_id)['items'][0])

    def test_temporary_provider_error_preserves_retry_deadline_and_translation(self):
        self.engine.db.execute("UPDATE jobs SET state='indexing',index_complete=0 WHERE id=?", (self.job_id,))
        error = ProviderTemporaryError(AppError('provider_index_quota'), retry_after=3600)
        before = time.time()
        self.assertTrue(self.engine._index_retry(self.job_id, error))
        job = self.engine.jobs()[0]
        self.assertGreaterEqual(job['retry_at'], before + 3600)
        self.assertEqual(job['error_code'], 'provider_index_quota')
        self.assertEqual(job['error'], 'Espera temporal del origen: ' + str(error))
        self.restart()
        restored = self.engine.jobs()[0]
        self.assertEqual(restored['retry_at'], job['retry_at'])
        self.assertEqual(restored['error_translations'], job['error_translations'])

    def test_file_check_and_folder_error_metadata_clear_when_overwritten(self):
        file = self.engine.files(self.job_id)['items'][0]
        self.engine._diagnostic_update('files', 'check_error', AppError('check_incomplete'), 'id=?', (file['id'],))
        self.engine._diagnostic_update('folders', 'error', AppError('check_google_html'), 'job_id=?', (self.job_id,))
        self.assertEqual(self.engine.jobs()[0]['index_error_translations']['en'], 'Google returned an HTML page')
        self.assertEqual(self.engine.files(self.job_id)['items'][0]['check_error_code'], 'check_incomplete')
        self.engine.db.execute("UPDATE folders SET error='original external diagnostic' WHERE job_id=?", (self.job_id,))
        job = self.engine.jobs()[0]
        self.assertEqual(job['index_error'], 'original external diagnostic')
        self.assertNotIn('index_error_code', job)

    def test_batch_failure_translations_persist_and_redact_private_details(self):
        source = 'https://example.com/other?token=private-secret'
        error = AppError('scheduler_failed', detail=source + ' ' + str(self.base))
        with patch.object(self.engine, 'create', side_effect=error):
            result = self.engine.create_batch([source], str(self.base))
        self.assertEqual(result['items'][0]['error_code'], 'scheduler_failed')
        self.restart()
        item = self.engine.get_batch(result['batch_id'])['items'][0]
        self.assertEqual(item['error_code'], 'scheduler_failed')
        for text in [item['error'], *item['error_translations'].values()]:
            self.assertNotIn('private-secret', text)
            self.assertNotIn(str(self.base), text)
            self.assertNotIn('https://', text)


if __name__ == '__main__':
    unittest.main()
