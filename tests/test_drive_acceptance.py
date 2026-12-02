import hashlib
import json
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

from drive_downloader import drive_acceptance
from drive_downloader.drive_acceptance import _load_inventory, reconcile
from drive_downloader.engine import Engine
from drive_downloader.google_drive_api import GoogleDriveAPI
from drive_downloader.providers import ProviderRegistry
from tests.test_google_drive_api import (
    CHILD, FILE, FOLDER, KEY, ROOT, SOURCE, MemorySession, file, metadata,
    page, response, wait_for_job, write_manifest,
)

class DriveAcceptanceTests(unittest.TestCase):
    def test_queue_inventory_paths_completed_states_and_original_bytes(self):
        second, shortcut = 'public_file_002', 'public_shortcut_003'
        content = {FILE: b'first', second: b'second'}
        entries = [
            {'id': CHILD, 'parent_id': ROOT, 'kind': 'folder', 'name': 'Nested'},
            {'id': FILE, 'parent_id': CHILD, 'kind': 'file', 'name': 'data.bin'},
            {'id': second, 'parent_id': CHILD, 'kind': 'file', 'name': 'Data.bin'},
            {'id': shortcut, 'parent_id': CHILD, 'kind': 'unsupported', 'name': 'Shortcut'},
        ]
        for entry in entries[1:3]:
            original = content[entry['id']]
            entry.update(size=len(original), sha256=hashlib.sha256(original).hexdigest())

        def reply(url, params):
            if url.endswith('/' + ROOT) or url.endswith('/' + CHILD):
                ident = url.rsplit('/', 1)[1]
                return metadata(dict(file(ident, 'Nested' if ident == CHILD else 'Corpus'), mimeType=FOLDER))
            if params['q'].startswith(f"'{ROOT}'"):
                return metadata(page([dict(file(CHILD, 'Nested'), mimeType=FOLDER)]))
            return metadata(page([
                file(FILE, 'data.bin'), file(second, 'Data.bin'),
                dict(file(shortcut, 'Shortcut'), mimeType='application/vnd.google-apps.shortcut'),
            ]))

        def download(file_id, resource_key, headers):
            data = content[file_id]
            return response(data, headers={'Content-Length': str(len(data))})

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            database, manifest = root / 'state.db', root / 'expected.jsonl'
            write_manifest(manifest, entries)
            session = MemorySession(reply)
            drive = GoogleDriveAPI(KEY, metadata_session_factory=lambda: session)
            engine = Engine(database, ProviderRegistry(drive=drive))
            try:
                job = engine.create(SOURCE, str(root))
                wait_for_job(engine, job, 'ready')
                with patch.object(drive, 'open_file', side_effect=download):
                    engine.start()
                    engine.action(job['id'], 'start')
                    wait_for_job(engine, job, 'completed')
                rows = engine.db.rows('SELECT source_id,path FROM files')
            finally:
                engine.close()

            result = reconcile(database, job['id'], manifest)
            self.assertTrue(result['inventory_and_bytes_reconciled'], result)
            self.assertTrue(result['has_nested_binary'])
            self.assertFalse(result['meets_binary_count'])
            self.assertEqual((result['discovered_entries'], result['binary_files_verified'],
                              result['bytes_verified']), (4, 2, 11))
            self.assertEqual(result['saved_file_states'], {'completed': 2, 'skipped': 1})
            self.assertNotIn(SOURCE, json.dumps(result))
            self.assertNotIn(KEY, json.dumps(result))

            read = drive_acceptance._read_file

            def update_during_hash(*arguments):
                with sqlite3.connect(database) as writer:
                    writer.execute("UPDATE jobs SET name='New job name' WHERE id=?", (job['id'],))
                return read(*arguments)

            with patch.object(drive_acceptance, '_read_file', side_effect=update_during_hash):
                concurrent = reconcile(database, job['id'], manifest)
            self.assertEqual(concurrent['differences'], {'database_changed_during_verification': 1})

            renamed = dict(entries[1], name='wrong.bin')
            write_manifest(manifest, [entries[0], renamed, *entries[2:]])
            mismatch = reconcile(database, job['id'], manifest)
            self.assertEqual(mismatch['differences'], {'hierarchy_or_name_mismatch': 1})
            write_manifest(manifest, entries)

            saved = next(row['path'] for row in rows if row['source_id'] == FILE)
            output = Path(job['destination']) / saved
            output.write_bytes(b'other')
            corrupted = reconcile(database, job['id'], manifest)
            self.assertEqual(corrupted['differences'], {'disk_size_or_sha256_mismatch': 1})
            output.unlink()
            outside = root / 'same-bytes'
            outside.write_bytes(b'first')
            output.symlink_to(outside)
            symlink = reconcile(database, job['id'], manifest)
            self.assertEqual(symlink['differences'], {'disk_size_or_sha256_mismatch': 1})

            with sqlite3.connect(database) as connection:
                connection.execute("UPDATE files SET state='failed' WHERE source_id=?", (FILE,))
            failed = reconcile(database, job['id'], manifest)
            self.assertEqual(failed['differences'], {'expected_file_not_completed': 1})

    def test_rejects_duplicate_ids_cycles_and_nonindependent_checksums(self):
        with tempfile.TemporaryDirectory() as directory:
            manifest = Path(directory) / 'expected.jsonl'
            folder = {'id': CHILD, 'parent_id': ROOT, 'kind': 'folder', 'name': 'Nested'}
            for entries in ([folder, folder], [dict(folder, parent_id=CHILD)],
                            [dict(folder, kind='file', size=0, sha256='only a receipt')]):
                write_manifest(manifest, entries)
                with self.assertRaises(ValueError):
                    _load_inventory(manifest)
