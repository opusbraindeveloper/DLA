import tempfile
import time
import unittest
from pathlib import Path

from drive_downloader.engine import Engine
from drive_downloader.selection import inherited_selection


class SelectionProvider:
    def __init__(self):
        self.entries = {'root': []}

    def parse(self, source):
        return {'id': 'root', 'provider': 'google-drive'}

    def list_folder(self, folder_id, resource_key=None):
        return {'name': 'Selection fixture', 'entries': self.entries.get(folder_id, []), 'complete': True}

    def open_file(self, *args, **kwargs):
        raise AssertionError('Selection never starts a transfer')


class SelectionTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.base = Path(self.temp.name)
        self.provider = SelectionProvider()
        self.engine = Engine(self.base / 'state.db', self.provider)
        self.add_job('job')

    def tearDown(self):
        self.engine.close()
        self.temp.cleanup()

    def add_job(self, ident):
        destination = self.base / ident
        destination.mkdir()
        stat = destination.stat()
        self.engine.db.execute('''INSERT INTO jobs
            (id,source,name,destination,device,inode,state,concurrency,index_complete,created)
            VALUES(?,?,?,?,?,?,'ready',1,1,?)''',
                               (ident, 'fixture', ident, str(destination), stat.st_dev, stat.st_ino, time.time()))
        self.add_folder('', job=ident, source='root')

    def add_folder(self, path, job='job', source=None):
        self.engine.db.execute('''INSERT INTO folders(job_id,source_id,path,path_key,state,seen_revision)
            VALUES(?,?,?,?,'completed',1)''', (job, source or path, path, path.casefold()))

    def add_file(self, path, job='job', size=10, selected=1, state='pending', status='new', retired=0, **metadata):
        values = dict(job_id=job, source_id=path, path=path, path_key=path.casefold(), size=size,
                      selected=selected, state=state, source_status=status, retired=retired,
                      source_parent=path.rpartition('/')[0] or 'root', source_name=path.rpartition('/')[2],
                      seen_revision=1)
        values.update(metadata)
        columns = ','.join(values)
        return self.engine.db.execute('INSERT INTO files(' + columns + ') VALUES(' + ','.join('?' for _ in values) + ')',
                                      list(values.values())).lastrowid

    def current(self):
        return self.engine.db.rows("SELECT * FROM files WHERE job_id='job' AND retired=0 ORDER BY id")

    def test_selection_and_rules_persist_across_engine_restart(self):
        self.add_folder('shots')
        a = self.add_file('shots/a.exr')
        self.add_file('outside.mov')
        result = self.engine.set_selection('job', {'folder': 'shots', 'selected': False})
        self.assertTrue(result['rule_persisted'])
        self.assertEqual(result['selected_count'], 1)
        self.engine.close()
        self.engine = Engine(self.base / 'state.db', self.provider)
        self.assertEqual(self.engine.db.rows('SELECT selected FROM files WHERE id=?', (a,))[0]['selected'], 0)
        self.assertFalse(inherited_selection(self.engine.db.conn, 'job', 'shots/new.exr'))
        self.assertTrue(self.engine.get_selection('job')['editable'])

    def test_deepest_rules_case_sensitive_and_parent_replaces_descendants(self):
        for folder in ('shots', 'shots/keep', 'shots/keep/deep'):
            self.add_folder(folder)
        for path in ('shots/a', 'shots/keep/b', 'shots/keep/deep/c', 'other/d'):
            self.add_file(path)
        self.engine.set_selection('job', {'folder': '', 'selected': False})
        self.engine.set_selection('job', {'folder': 'shots/keep', 'selected': True})
        c = self.engine.db.conn
        self.assertFalse(inherited_selection(c, 'job', 'shots/new'))
        self.assertTrue(inherited_selection(c, 'job', 'shots/keep/new'))
        self.assertFalse(inherited_selection(c, 'job', 'Shots/keep/new'))
        self.assertFalse(inherited_selection(c, 'job', 'shots/keeper/new'))
        self.engine.set_selection('job', {'folder': 'shots', 'selected': False})
        self.assertEqual([r['path'] for r in self.engine.db.rows('SELECT path FROM selection_rules ORDER BY path')], ['', 'shots'])
        self.assertFalse(inherited_selection(c, 'job', 'shots/keep/new'))

    def test_new_index_entries_inherit_folder_rule_and_versions_copy_file_choice(self):
        self.add_folder('shots', source='remote-shots')
        old_id = self.add_file('shots/old.exr', state='completed', bytes=10, md5='old')
        (self.base / 'job' / 'shots').mkdir()
        (self.base / 'job' / 'shots' / 'old.exr').write_bytes(b'0123456789')
        self.engine.set_selection('job', {'folder': 'shots', 'selected': False})
        self.provider.entries = {
            'root': [{'id': 'remote-shots', 'name': 'shots', 'kind': 'folder', 'resource_key': None}],
            'remote-shots': [
                {'id': 'shots/old.exr', 'name': 'old.exr', 'kind': 'file', 'size': 11, 'md5': 'new', 'resource_key': None},
                {'id': 'remote-new', 'name': 'new.exr', 'kind': 'file', 'size': 12, 'md5': None, 'resource_key': None},
            ],
        }
        self.engine.refresh_index('job')
        deadline = time.monotonic() + 5
        while 'job' in self.engine.indexing and time.monotonic() < deadline:
            time.sleep(.01)
        self.assertNotIn('job', self.engine.indexing)
        self.assertEqual(self.engine.get('job')['state'], 'ready', self.engine.get('job'))
        rows = self.current()
        self.assertEqual(len(rows), 2)
        self.assertTrue(all(row['selected'] == 0 for row in rows))
        self.assertTrue(any(row['source_id'] == 'remote-new' for row in rows))
        self.assertEqual(self.engine.db.rows('SELECT retired,bytes,state FROM files WHERE id=?', (old_id,))[0],
                         {'retired': 1, 'bytes': 10, 'state': 'completed'})

    def test_literal_percent_and_underscore_paths_and_search(self):
        for folder in ('x_%', 'x_A', 'x_%/sub'):
            self.add_folder(folder)
        self.add_file('x_%/a_%.exr')
        self.add_file('x_%/sub/a.exr')
        self.add_file('x_A/a.exr')
        self.engine.set_selection('job', {'folder': 'x_%', 'selected': False})
        self.assertEqual([row['selected'] for row in self.current()], [0, 0, 1])
        self.assertEqual(self.engine.browse_tree('job', 'x_%', search='_%')['total'], 2)
        self.assertFalse(inherited_selection(self.engine.db.conn, 'job', 'x_%/new'))
        self.assertTrue(inherited_selection(self.engine.db.conn, 'job', 'x_A/new'))

    def test_folder_prefix_and_covering_index_on_existing_database(self):
        for folder in ('shots', 'shots.', 'shots0', 'shots/área'):
            self.add_folder(folder)
        for path in ('shots/a.exr', 'shots/área/b.exr', 'shots./c.exr', 'shots0/d.exr'):
            self.add_file(path)
        self.engine.db.execute('DROP INDEX files_tree_live')
        self.engine.close()
        self.engine = Engine(self.base / 'state.db', self.provider)
        self.assertTrue(self.engine.db.rows(
            "SELECT name FROM sqlite_master WHERE type='index' AND name='files_tree_live'"))
        result = self.engine.browse_tree('job', 'shots')
        self.assertEqual([item['path'] for item in result['items']], ['shots/área', 'shots/a.exr'])
        self.engine.set_selection('job', {'folder': 'shots', 'selected': False})
        self.assertEqual([row['selected'] for row in self.current()], [0, 0, 1, 1])

    def test_filtered_folder_selection_changes_only_current_matching_files(self):
        self.add_folder('shots')
        self.add_file('shots/hero.exr')
        self.add_file('shots/hero.mov')
        self.add_file('shots/background.exr')
        result = self.engine.set_selection('job', {'folder': 'shots', 'selected': False, 'search': 'hero', 'extension': 'EXR'})
        self.assertEqual(result['scope'], 'filtered')
        self.assertFalse(result['rule_persisted'])
        self.assertEqual(result['changed_files'], 1)
        self.assertEqual([row['selected'] for row in self.current()], [0, 1, 1])
        self.assertTrue(inherited_selection(self.engine.db.conn, 'job', 'shots/new.exr'))

    def test_wrong_ids_reject_entire_request_and_do_not_change_rules(self):
        a = self.add_file('a')
        self.add_job('other')
        foreign = self.add_file('b', job='other')
        missing = self.add_file('missing', status='missing')
        retired = self.add_file('retired', retired=1)
        unsupported = self.add_file('doc', status='unsupported', selected=0)
        for ids in ([a, foreign], [a, missing], [a, retired], [a, unsupported], [a, 999999]):
            with self.subTest(ids=ids), self.assertRaises(ValueError):
                self.engine.set_selection('job', {'file_ids': ids, 'selected': False})
            self.assertEqual(self.engine.db.rows('SELECT selected FROM files WHERE id=?', (a,))[0]['selected'], 1)
        self.assertEqual(self.engine.db.rows('SELECT * FROM selection_rules'), [])

    def test_validation_and_busy_checks_are_atomic(self):
        a = self.add_file('a')
        invalid = [
            {'file_ids': [a], 'selected': 0}, {'file_ids': [True], 'selected': False},
            {'file_ids': [], 'selected': False}, {'file_ids': [a] * 201, 'selected': False},
            {'file_ids': [a, a], 'selected': False}, {'folder': '../a', 'selected': False},
            {'folder': '/a', 'selected': False}, {'folder': 'a\\b', 'selected': False},
            {'folder': 'absent', 'selected': False}, {'folder': '', 'search': 'a' * 201, 'selected': False},
            {'folder': '', 'extension': 'a' * 33, 'selected': False},
            {'folder': '', 'file_ids': [a], 'selected': False},
            {'folder': '', 'unknown': 1, 'selected': False},
        ]
        for data in invalid:
            with self.subTest(data=data), self.assertRaises(ValueError):
                self.engine.set_selection('job', data)
        for state in ('running', 'indexing', 'checking'):
            self.engine.db.execute('UPDATE jobs SET state=? WHERE id=?', (state, 'job'))
            self.assertFalse(self.engine.get_selection('job')['editable'])
            with self.assertRaises(ValueError):
                self.engine.set_selection('job', {'file_ids': [a], 'selected': False})
        self.engine.db.execute("UPDATE jobs SET state='paused' WHERE id='job'")
        for busy in (self.engine.indexing, self.engine.checking):
            busy.add('job')
            with self.assertRaises(ValueError):
                self.engine.set_selection('job', {'file_ids': [a], 'selected': False})
            busy.clear()
        self.engine.active[a] = {'job_id': 'job'}
        with self.assertRaises(ValueError):
            self.engine.set_selection('job', {'file_ids': [a], 'selected': False})
        self.engine.active.clear()
        self.engine.db.execute("UPDATE jobs SET index_complete=0 WHERE id='job'")
        with self.assertRaises(ValueError):
            self.engine.set_selection('job', {'file_ids': [a], 'selected': False})
        self.assertEqual(self.current()[0]['selected'], 1)
        self.assertEqual(self.engine.db.rows('SELECT * FROM selection_rules'), [])

    def test_completed_and_partial_bytes_are_preserved_and_pending_selection_is_ready(self):
        a = self.add_file('a.exr', state='completed', bytes=10, local_hash='receipt', verification='source-md5')
        b = self.add_file('b.exr', bytes=4, selected=0, etag='"v1"', prefix_hash='prefix')
        destination = self.base / 'job' / 'a.exr'
        destination.write_bytes(b'keep bytes')
        part = self.base / 'job' / ('.gdd-' + str(b) + '.part')
        part.write_bytes(b'keep')
        before = self.current()
        self.engine.db.execute("UPDATE jobs SET state='completed' WHERE id='job'")
        self.engine.set_selection('job', {'file_ids': [a], 'selected': False})
        self.engine.set_selection('job', {'file_ids': [a], 'selected': True})
        self.assertEqual(self.engine.get('job')['state'], 'completed')
        self.engine.set_selection('job', {'file_ids': [b], 'selected': True})
        self.assertEqual(self.engine.get('job')['state'], 'ready')
        for expected, actual in zip(before, self.current()):
            self.assertEqual({k: v for k, v in expected.items() if k != 'selected'},
                             {k: v for k, v in actual.items() if k != 'selected'})
        self.assertEqual(destination.read_bytes(), b'keep bytes')
        self.assertEqual(part.read_bytes(), b'keep')

    def test_summary_excludes_missing_and_retired_and_separates_unsupported(self):
        self.add_file('known', size=20)
        self.add_file('unknown', size=None)
        self.add_file('excluded', size=30, selected=0)
        self.add_file('native', size=None, selected=0, status='unsupported', state='skipped')
        self.add_file('missing', status='missing')
        self.add_file('retired', retired=1)
        result = self.engine.get_selection('job')
        self.assertEqual((result['total_count'], result['supported_files'], result['unsupported_files']), (4, 3, 1))
        self.assertEqual((result['selected_count'], result['selected_known_bytes'], result['selected_unknown_count']), (2, 20, 1))
        self.assertEqual(result['excluded_files'], 1)

    def test_tree_mixed_folders_direct_filters_and_size_sort(self):
        for folder in ('shots', 'shots/deep', 'empty'):
            self.add_folder(folder)
        self.add_file('shots/a.exr', size=20)
        self.add_file('shots/deep/b.exr', size=None, selected=0)
        self.add_file('root.mov', size=100)
        self.add_file('root.exr', size=1)
        native = self.add_file('native.doc', status='unsupported', selected=0, state='skipped')
        result = self.engine.browse_tree('job', search='root', extension='exr')
        self.assertEqual([item['name'] for item in result['items']], ['empty', 'shots', 'root.exr'])
        shots = result['items'][1]
        self.assertIsNone(shots['selected'])
        self.assertEqual((shots['total_count'], shots['selected_count'], shots['selected_known_bytes']), (2, 1, 20))
        self.assertIsNone(shots['size'])
        self.assertTrue(result['items'][0]['selected'])
        inside = self.engine.browse_tree('job', 'shots')
        self.assertEqual([item['path'] for item in inside['items']], ['shots/deep', 'shots/a.exr'])
        sized = self.engine.browse_tree('job', sort='size')
        self.assertEqual([item['name'] for item in sized['items'] if item['kind'] == 'file'],
                         ['root.mov', 'native.doc', 'root.exr'])
        self.assertFalse(next(item for item in sized['items'] if item['id'] == native)['selectable'])

    def test_20001_files_are_paged_without_omissions(self):
        with self.engine.db.transaction() as c:
            c.executemany('''INSERT INTO files(job_id,source_id,path,path_key,size,source_status)
                VALUES('job',?,?,?,1,'new')''',
                          ((str(i), f'f{i:05d}.exr', f'f{i:05d}.exr') for i in range(20001)))
        first = self.engine.browse_tree('job', limit=100)
        last = self.engine.browse_tree('job', offset=20000, limit=100)
        self.assertEqual(first['total'], 20001)
        self.assertEqual(len(first['items']), 100)
        self.assertEqual(first['items'][-1]['name'], 'f00099.exr')
        self.assertEqual([row['name'] for row in last['items']], ['f20000.exr'])
        past_end = self.engine.browse_tree('job', offset=20001)
        self.assertEqual((past_end['total'], past_end['items']), (20001, []))
        self.assertEqual(past_end['summary'], last['summary'])
        empty_filter = self.engine.browse_tree('job', search='absent')
        self.assertEqual((empty_filter['total'], empty_filter['items']), (0, []))
        self.assertEqual(empty_filter['summary'], last['summary'])
        for options in ({'limit': 101}, {'offset': -1}, {'sort': 'size; DROP TABLE files'}):
            with self.subTest(options=options), self.assertRaises(ValueError):
                self.engine.browse_tree('job', **options)


if __name__ == '__main__':
    unittest.main()
