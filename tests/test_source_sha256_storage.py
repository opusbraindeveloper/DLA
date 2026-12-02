"""Schema-4 migration uses synthetic databases only; no in-place downgrade."""
import contextlib
import sqlite3
import tempfile
import types
import unittest
from pathlib import Path
from unittest.mock import patch

from drive_downloader.diagnostics import install, write_diagnostic
from drive_downloader.errors import AppError
from drive_downloader.storage import Database, SCHEMA
from tests.legacy_storage import legacy_storage_source


def schema3_fixture(path, *, version=3, populated=True):
    """Build the old schema directly, without rewriting a new database's version."""
    with sqlite3.connect(path) as connection:
        connection.executescript(SCHEMA)
        columns = {
            'jobs': [('revision', 'INTEGER NOT NULL DEFAULT 1'), ('last_indexed_at', 'REAL'),
                     ('last_verified_at', 'REAL'), ('name_custom', 'INTEGER NOT NULL DEFAULT 0')],
            'folders': [('seen_revision', 'INTEGER NOT NULL DEFAULT 0'), ('path_key', 'TEXT')],
            'files': [('source_parent', "TEXT NOT NULL DEFAULT ''"), ('source_name', 'TEXT'),
                      ('seen_revision', 'INTEGER NOT NULL DEFAULT 0'),
                      ('source_status', "TEXT NOT NULL DEFAULT 'unverified'"),
                      ('retired', 'INTEGER NOT NULL DEFAULT 0'), ('remote_modified', 'TEXT'),
                      ('checked_at', 'REAL'), ('check_error', 'TEXT')],
        }
        for table, definitions in columns.items():
            for name, definition in definitions:
                connection.execute(f'ALTER TABLE {table} ADD COLUMN {name} {definition}')
        connection.execute('CREATE INDEX files_source ON files(job_id,source_id,source_parent,retired)')
        connection.execute('CREATE INDEX folders_path ON folders(job_id,path_key)')
        if version == 3:
            connection.execute('ALTER TABLE files ADD COLUMN selected INTEGER NOT NULL DEFAULT 1')
            connection.execute('''CREATE INDEX files_selected_queue
                ON files(job_id,selected,state,retired,next_attempt)''')
        install(connection)
        if populated:
            connection.execute('''INSERT INTO jobs
                (id,source,name,destination,device,inode,state,concurrency,created)
                VALUES('job','https://example.test/','project','/not-real',1,2,'paused',2,3)''')
            connection.execute('''INSERT INTO files
                (id,job_id,source_id,path,path_key,state,bytes,local_hash,source_status)
                VALUES(1,'job','file','folder/file','folder/file','complete',13,'local receipt','available')''')
            if version == 3:
                connection.execute('UPDATE files SET selected=0 WHERE id=1')
                connection.execute("INSERT INTO selection_rules VALUES('job','folder',0)")
            write_diagnostic(connection, 'files', 1, 'error', AppError('preferences_invalid'))
        connection.execute(f'PRAGMA user_version={version}')


class SourceSHA256StorageTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.base = Path(self.temp.name)
        self.path = self.base / 'state.sqlite'

    def open_database(self):
        db = Database(self.path)
        self.addCleanup(db.close)
        return db

    def test_fresh_database_is_schema4_without_backup(self):
        db = self.open_database()
        self.assertEqual(db.rows('PRAGMA user_version'), [{'user_version': 4}])
        info = {row['name']: row for row in db.rows('PRAGMA table_info(files)')}
        self.assertEqual(info['source_sha256']['type'], 'TEXT')
        self.assertEqual(info['source_sha256']['notnull'], 0)
        self.assertEqual(list(self.base.glob('*.bak')), [])

    def test_populated_schema3_preserves_data_selection_and_diagnostics(self):
        schema3_fixture(self.path)
        with sqlite3.connect(self.path) as old:
            files = old.execute('SELECT * FROM files').fetchall()
            jobs = old.execute('SELECT * FROM jobs').fetchall()
            diagnostics = old.execute('SELECT * FROM diagnostic_records').fetchall()
        db = self.open_database()
        self.assertEqual(db.rows('PRAGMA user_version'), [{'user_version': 4}])
        self.assertEqual([tuple(row)[:-1] for row in db.conn.execute('SELECT * FROM files')], files)
        self.assertEqual(db.rows('SELECT source_sha256,selected FROM files'),
                         [{'source_sha256': None, 'selected': 0}])
        self.assertEqual([tuple(row) for row in db.conn.execute('SELECT * FROM jobs')], jobs)
        self.assertEqual([tuple(row) for row in db.conn.execute('SELECT * FROM diagnostic_records')], diagnostics)
        self.assertEqual(db.rows('SELECT * FROM selection_rules'),
                         [{'job_id': 'job', 'path': 'folder', 'selected': 0}])
        # The old trigger still invalidates diagnostic metadata when raw text changes.
        db.execute("UPDATE files SET error='replacement' WHERE id=1")
        self.assertEqual(db.rows('SELECT * FROM diagnostic_records'), [])

    def test_migration_backup_is_complete_integrity_checked_schema3(self):
        schema3_fixture(self.path)
        self.open_database()
        backups = list(self.base.glob('state.sqlite.pre-source-sha256-v3-*.bak'))
        self.assertEqual(len(backups), 1)
        with sqlite3.connect(backups[0]) as backup:
            self.assertEqual(backup.execute('PRAGMA integrity_check').fetchone(), ('ok',))
            self.assertEqual(backup.execute('PRAGMA user_version').fetchone(), (3,))
            self.assertNotIn('source_sha256', [row[1] for row in backup.execute('PRAGMA table_info(files)')])
            self.assertEqual(backup.execute('SELECT selected,bytes,local_hash FROM files').fetchone(),
                             (0, 13, 'local receipt'))
            self.assertEqual(backup.execute('SELECT count(*) FROM diagnostic_records').fetchone(), (1,))
            self.assertEqual(backup.execute('SELECT selected FROM selection_rules').fetchone(), (0,))
        self.assertEqual(backups[0].stat().st_mode & 0o777, 0o600)

    def test_recovery_only_schema3_is_backed_up(self):
        schema3_fixture(self.path, populated=False)
        with sqlite3.connect(self.path) as connection:
            connection.execute('CREATE TABLE recovery (key TEXT PRIMARY KEY,value REAL NOT NULL)')
            connection.execute("INSERT INTO recovery VALUES('provider_retry_at',123456789)")
        db = Database(self.path)
        db.close()
        backups = list(self.path.parent.glob(self.path.name + '.pre-source-sha256-v3-*.bak'))
        self.assertEqual(len(backups), 1)
        with sqlite3.connect(backups[0]) as connection:
            self.assertEqual(connection.execute('PRAGMA user_version').fetchone()[0], 3)
            self.assertEqual(connection.execute('SELECT value FROM recovery').fetchone()[0], 123456789)

    def test_empty_schema3_does_not_create_backup(self):
        schema3_fixture(self.path, populated=False)
        self.open_database()
        self.assertEqual(list(self.base.glob('*.bak')), [])

    def test_preferences_only_schema3_gets_backup(self):
        schema3_fixture(self.path, populated=False)
        with sqlite3.connect(self.path) as old:
            old.execute("INSERT INTO preferences VALUES('locale','en')")
        db = self.open_database()
        self.assertEqual(db.rows('SELECT * FROM preferences'), [{'key': 'locale', 'value': 'en'}])
        self.assertEqual(len(list(self.base.glob('*.pre-source-sha256-v3-*.bak'))), 1)

    def test_schema2_keeps_preselection_and_schema3_backups(self):
        schema3_fixture(self.path, version=2)
        db = self.open_database()
        self.assertEqual(db.rows('PRAGMA user_version'), [{'user_version': 4}])
        self.assertEqual(db.rows('SELECT selected,source_sha256 FROM files'),
                         [{'selected': 1, 'source_sha256': None}])
        for prefix, version, has_selected in (('pre-selection-v2', 2, False),
                                              ('pre-source-sha256-v3', 3, True)):
            backups = list(self.base.glob(f'*.{prefix}-*.bak'))
            self.assertEqual(len(backups), 1)
            with sqlite3.connect(backups[0]) as backup:
                self.assertEqual(backup.execute('PRAGMA integrity_check').fetchone(), ('ok',))
                self.assertEqual(backup.execute('PRAGMA user_version').fetchone(), (version,))
                columns = [row[1] for row in backup.execute('PRAGMA table_info(files)')]
                self.assertEqual('selected' in columns, has_selected)
                self.assertNotIn('source_sha256', columns)

    def test_digest_constraint_rejects_malformed_values_for_insert_and_update(self):
        db = self.open_database()
        db.execute("INSERT INTO files(job_id,source_id,path,path_key) VALUES('job','file','file','file')")
        for value in ('', 'a' * 63, 'a' * 65, 'g' * 64, 'a' * 63 + '\n',
                      'a' * 63 + '\x00', 'a' * 64 + '\x00', '\x00' + 'a' * 63,
                      'é' * 64, b'a' * 64, 123):
            with self.subTest(value=repr(value)):
                with self.assertRaises(sqlite3.IntegrityError):
                    db.execute('UPDATE files SET source_sha256=?', (value,))
                with self.assertRaises(sqlite3.IntegrityError):
                    db.execute('''INSERT INTO files(job_id,source_id,path,path_key,source_sha256)
                        VALUES('job','other','other','other',?)''', (value,))
        self.assertEqual(db.rows('SELECT source_sha256 FROM files'), [{'source_sha256': None}])

    def test_digest_constraint_accepts_null_and_exact_hex_without_canonicalizing(self):
        db = self.open_database()
        for index, value in enumerate((None, 'a' * 64, 'ABCDEF0123456789' * 4)):
            db.execute('''INSERT INTO files(job_id,source_id,path,path_key,source_sha256)
                VALUES('job',?,?,?,?)''', (str(index), str(index), str(index), value))
        self.assertEqual(db.rows('SELECT source_sha256 FROM files ORDER BY id'),
                         [{'source_sha256': value} for value in (None, 'a' * 64, 'ABCDEF0123456789' * 4)])

    def test_existing_backup_is_never_replaced_and_failure_releases_lock(self):
        schema3_fixture(self.path)
        backup = self.path.with_name(self.path.name + '.pre-source-sha256-v3-123.bak')
        backup.write_bytes(b'preserve existing backup')
        with patch('drive_downloader.storage.time.time_ns', return_value=123):
            with self.assertRaises(FileExistsError):
                Database(self.path)
        self.assertEqual(backup.read_bytes(), b'preserve existing backup')
        with sqlite3.connect(self.path) as old:
            self.assertEqual(old.execute('PRAGMA user_version').fetchone(), (3,))
            self.assertNotIn('source_sha256', [row[1] for row in old.execute('PRAGMA table_info(files)')])
        self.open_database()

    def test_reopen_schema4_is_idempotent_and_creates_no_new_backup(self):
        schema3_fixture(self.path)
        db = Database(self.path)
        db.execute('UPDATE files SET source_sha256=?', ('b' * 64,))
        db.close()
        backups = set(self.base.glob('*.bak'))
        reopened = self.open_database()
        self.assertEqual(reopened.rows('SELECT source_sha256 FROM files'), [{'source_sha256': 'b' * 64}])
        self.assertEqual(set(self.base.glob('*.bak')), backups)

    def test_interrupted_migration_rolls_back_column_and_version(self):
        schema3_fixture(self.path)
        transaction = Database.transaction

        class FailVersionWrite:
            def __init__(self, connection):
                self.connection = connection

            def execute(self, sql, *args):
                if sql == 'PRAGMA user_version=4':
                    raise OSError('simulated migration interruption')
                return self.connection.execute(sql, *args)

        @contextlib.contextmanager
        def interrupted_transaction(db):
            with transaction(db) as connection:
                yield FailVersionWrite(connection)

        with patch.object(Database, 'transaction', interrupted_transaction):
            with self.assertRaisesRegex(OSError, 'interruption'):
                Database(self.path)
        with sqlite3.connect(self.path) as old:
            self.assertEqual(old.execute('PRAGMA user_version').fetchone(), (3,))
            self.assertNotIn('source_sha256', [row[1] for row in old.execute('PRAGMA table_info(files)')])
            self.assertEqual(old.execute('SELECT selected,bytes FROM files').fetchone(), (0, 13))
        self.assertEqual(len(list(self.base.glob('*.pre-source-sha256-v3-*.bak'))), 1)
        self.open_database()

    def test_future_versions_are_refused_before_schema_creation(self):
        for version in (10, 100):
            path = self.base / f'future-{version}.sqlite'
            with sqlite3.connect(path) as future:
                future.execute(f'PRAGMA user_version={version}')
            with self.subTest(version=version), self.assertRaisesRegex(RuntimeError, 'posterior'):
                Database(path)
            with sqlite3.connect(path) as unchanged:
                self.assertEqual(unchanged.execute('PRAGMA user_version').fetchone(), (version,))
                self.assertEqual(unchanged.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall(), [])

    def test_exact_previous_head_storage_refuses_schema4(self):
        source = legacy_storage_source('a94d571')
        legacy = types.ModuleType('drive_downloader._schema3_storage_test')
        legacy.__package__ = 'drive_downloader'
        exec(compile(source, '<pinned-schema3-storage>', 'exec'), legacy.__dict__)
        self.assertIn('if version > 3:', source)
        db = Database(self.path)
        db.execute("INSERT INTO files(job_id,source_id,path,path_key,source_sha256) VALUES('job','file','file','file',?)",
                   ('a' * 64,))
        db.close()
        with self.assertRaisesRegex(RuntimeError, 'posterior'):
            legacy.Database(self.path)
        reopened = self.open_database()
        self.assertEqual(reopened.rows('PRAGMA user_version'), [{'user_version': 4}])
        self.assertEqual(reopened.rows('SELECT source_sha256 FROM files'), [{'source_sha256': 'a' * 64}])


if __name__ == '__main__':
    unittest.main()
