import sqlite3
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

from drive_downloader.engine import Engine
from drive_downloader.plans import DownloadPlan
from tests.test_engine import TransferServer, FakeProvider, entry, wait_for, PAYLOAD, ROOT_ID


class SelectionTransferTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.base = Path(self.temp.name)
        self.server = TransferServer()
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.provider = FakeProvider(self.server, [entry('a', 'a.exr'), entry('b', 'b.exr')])
        self.engine = Engine(self.base/'tasks.db', self.provider)
        self.job = self.engine.create(ROOT_ID, str(self.base))
        self.ident = self.job['id']
        wait_for(lambda: self.engine.get(self.ident)['index_complete'] and self.ident not in self.engine.indexing)

    def tearDown(self):
        self.engine.close()
        self.server.shutdown(); self.server.server_close(); self.thread.join(3)
        self.temp.cleanup()

    def test_restart_downloads_only_selected_then_inclusion_preserves_completed_bytes(self):
        files = self.engine.files(self.ident)['items']
        self.engine.set_selection(self.ident, {'selected': False, 'file_ids': [files[1]['id']]})
        exported = self.engine.download_plan(self.ident).to_dict()
        self.assertEqual(exported['schema_version'], 3)
        self.assertEqual([f['selected'] for f in exported['items']], [True, False])
        self.engine.close()
        self.engine = Engine(self.base/'tasks.db', self.provider)
        self.engine.action(self.ident, 'start'); self.engine.start()
        wait_for(lambda: self.engine.get(self.ident)['state'] == 'completed')
        self.assertEqual({i for i, _ in self.server.requests_seen}, {'a'})
        self.assertEqual((Path(self.job['destination'])/'a.exr').read_bytes(), PAYLOAD)
        self.assertFalse((Path(self.job['destination'])/'b.exr').exists())
        stats = self.engine.jobs()[0]
        self.assertEqual((stats['total_files'], stats['all_files'], stats['excluded_files']), (1, 2, 1))
        self.engine.set_selection(self.ident, {'selected': True, 'file_ids': [files[1]['id']]})
        self.assertEqual(self.engine.get(self.ident)['state'], 'ready')
        self.engine.action(self.ident, 'start')
        wait_for(lambda: self.engine.get(self.ident)['state'] == 'completed')
        self.assertEqual([i for i, _ in self.server.requests_seen].count('a'), 1)
        self.assertEqual((Path(self.job['destination'])/'b.exr').read_bytes(), PAYLOAD)

    def test_root_rule_applies_to_new_discovery_and_zero_selection_cannot_start(self):
        self.engine.set_selection(self.ident, {'selected': False, 'folder': ''})
        with self.assertRaisesRegex(ValueError, 'Selecciona'):
            self.engine.action(self.ident, 'start')
        self.provider.entries.append(entry('c', 'new.exr'))
        self.engine.action(self.ident, 'index')
        wait_for(lambda: self.engine.get(self.ident)['index_complete'] and self.ident not in self.engine.indexing)
        self.assertEqual([r['selected'] for r in self.engine.files(self.ident)['items']], [0, 0, 0])
        self.assertEqual(self.server.requests_seen, [])

    def test_v1_plan_defaults_selection_true_and_bad_boolean_rejected(self):
        data = self.engine.download_plan(self.ident).to_dict(schema_version=2)
        data['schema_version'] = 1
        for row in data['items']:
            del row['selected']
        self.assertTrue(all(item.selected for item in DownloadPlan.from_dict(data).items))
        data['schema_version'] = True
        with self.assertRaises(ValueError):
            DownloadPlan.from_dict(data)

    def test_job_summary_does_not_mix_pre_selection_state_with_post_selection_counts(self):
        rows = self.engine.files(self.ident)['items']
        self.engine.db.execute("UPDATE files SET state='completed' WHERE id=?", (rows[0]['id'],))
        self.engine.set_selection(self.ident, {'selected': False, 'file_ids': [rows[1]['id']]})
        self.engine.db.execute("UPDATE jobs SET state='completed' WHERE id=?", (self.ident,))
        attempted, finished = threading.Event(), threading.Event()
        threads = []
        def change():
            attempted.set()
            self.engine.set_selection(self.ident, {'selected': True, 'file_ids': [rows[1]['id']]})
            finished.set()
        original = self.engine.db.rows
        def interleave(sql, args=()):
            result = original(sql, args)
            if sql.startswith('SELECT j.rowid AS diagnostic_rowid,j.*,coalesce') and not threads:
                thread = threading.Thread(target=change); threads.append(thread); thread.start()
                self.assertTrue(attempted.wait(2))
                finished.wait(.1)
            return result
        with patch.object(self.engine.db, 'rows', side_effect=interleave):
            snapshot = self.engine.jobs()[0]
        threads[0].join(3)
        self.assertTrue(finished.is_set())
        self.assertEqual((snapshot['state'], snapshot['total_files']), ('completed', 1))
        current = self.engine.jobs()[0]
        self.assertEqual((current['state'], current['total_files']), ('ready', 2))

    def test_populated_v2_backup_precedes_selection_migration_and_is_restorable(self):
        self.engine.close()
        path = self.base/'tasks.db'
        with sqlite3.connect(path) as connection:
            connection.execute('DROP INDEX files_selected_queue')
            connection.execute('DROP INDEX files_tree_live')
            connection.execute('ALTER TABLE files DROP COLUMN selected')
            connection.execute('ALTER TABLE files DROP COLUMN source_sha256')
            connection.execute('PRAGMA user_version=2')
        self.engine = Engine(path, self.provider)
        backups = list(self.base.glob('tasks.db.pre-selection-v2-*.bak'))
        self.assertEqual(len(backups), 1)
        with sqlite3.connect(backups[0]) as connection:
            self.assertEqual(connection.execute('PRAGMA integrity_check').fetchone()[0], 'ok')
            self.assertEqual(connection.execute('PRAGMA user_version').fetchone()[0], 2)
            self.assertNotIn('selected', [r[1] for r in connection.execute('PRAGMA table_info(files)')])
            self.assertEqual(connection.execute('SELECT count(*) FROM files').fetchone()[0], 2)
        self.assertEqual(self.engine.db.rows('PRAGMA user_version')[0]['user_version'], 4)
