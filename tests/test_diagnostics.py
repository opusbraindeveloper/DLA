import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from drive_downloader.diagnostics import (
    FIELDS, enrich_rows, install, set_diagnostic, write_diagnostic,
)
from drive_downloader.errors import AppError
from drive_downloader.storage import Database


class DiagnosticTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.path = Path(self.temp.name) / 'state.sqlite'
        self.db = Database(self.path)
        self.addCleanup(lambda: self.db.close())
        install(self.db.conn)
        self.db.execute('''INSERT INTO jobs
            (id,source,name,destination,device,inode,state,concurrency,created)
            VALUES('job','source','name','/destination',1,1,'paused',1,1)''')
        self.db.execute("INSERT INTO folders(job_id,source_id,path) VALUES('job','folder','folder')")
        self.db.execute('''INSERT INTO files(job_id,source_id,path,path_key)
            VALUES('job','file','folder/file','folder/file')''')
        self.db.execute('''INSERT INTO batch_items(batch_id,ordinal,source,status)
            VALUES('batch',1,'source','failed')''')
        self.rowids = {table: self.db.rows(f'SELECT rowid AS r FROM {table}')[0]['r']
                       for table in FIELDS}

    def rows(self, table, fields):
        return enrich_rows(self.db, table, self.db.rows(
            f'SELECT rowid AS diagnostic_rowid,* FROM {table}'), fields)

    def test_durable_reopen_preserves_schema_version_raw_columns_and_counts(self):
        counts = {table: len(self.db.rows(f'SELECT * FROM {table}')) for table in FIELDS}
        columns = {table: self.db.rows(f'PRAGMA table_info({table})') for table in FIELDS}
        for table, fields in FIELDS.items():
            for field in fields:
                set_diagnostic(self.db, table, self.rowids[table], field,
                               AppError('batch_links_invalid', positions='1, 3'))
        self.db.close()
        self.db = Database(self.path)
        install(self.db.conn)
        install(self.db.conn)
        self.assertEqual(self.db.rows('PRAGMA user_version')[0]['user_version'], 4)
        for table, fields in FIELDS.items():
            self.assertEqual(self.db.rows(f'PRAGMA table_info({table})'), columns[table])
            rows = self.rows(table, fields)
            self.assertEqual(len(rows), counts[table])
            for field in fields:
                self.assertEqual(rows[0][field], 'Corrige los enlaces del lote: 1, 3')
                self.assertEqual(rows[0][field + '_code'], 'batch_links_invalid')
                self.assertEqual(rows[0][field + '_translations']['en'], 'Correct the batch links: 1, 3')
                self.assertNotIn('diagnostic_rowid', rows[0])
        self.assertEqual(self.rows('jobs', ['error'])[0]['id'], 'job')

    def test_sql_assignment_always_invalidates_even_same_text_and_null(self):
        for table, fields in FIELDS.items():
            for field in fields:
                for replacement in ('provider says no', str(AppError('preferences_invalid')), None):
                    with self.subTest(table=table, field=field, replacement=replacement):
                        set_diagnostic(self.db, table, self.rowids[table], field,
                                       AppError('preferences_invalid'))
                        # Independent old-engine connection also runs triggers.
                        with sqlite3.connect(self.path) as legacy:
                            legacy.execute(f'UPDATE {table} SET {field}=? WHERE rowid=?',
                                           (replacement, self.rowids[table]))
                        row = self.rows(table, [field])[0]
                        self.assertEqual(row[field], replacement)
                        self.assertNotIn(field + '_code', row)
                        self.assertNotIn(field + '_translations', row)

    def test_delete_clears_all_fields_for_each_table(self):
        for table, fields in FIELDS.items():
            for field in fields:
                set_diagnostic(self.db, table, self.rowids[table], field,
                               AppError('preferences_invalid'))
            self.db.execute(f'DELETE FROM {table} WHERE rowid=?', (self.rowids[table],))
        self.assertEqual(self.db.rows('SELECT * FROM diagnostic_records'), [])

    def test_replace_same_rowid_clears_metadata_without_recursive_triggers(self):
        set_diagnostic(self.db, 'folders', self.rowids['folders'], 'error',
                       AppError('preferences_invalid'))
        self.db.execute('''INSERT OR REPLACE INTO folders(rowid,job_id,source_id,path,error)
            VALUES(?, 'job','folder','folder',?)''',
                        (self.rowids['folders'], str(AppError('preferences_invalid'))))
        self.assertEqual(self.db.rows('SELECT * FROM diagnostic_records'), [])

    def test_unknown_values_never_infer_code_and_raw_text_is_exact(self):
        for value in (str(AppError('preferences_invalid')), RuntimeError('provider <failure>'), None):
            set_diagnostic(self.db, 'jobs', self.rowids['jobs'], 'error', value)
            row = self.rows('jobs', ['error'])[0]
            self.assertEqual(row['error'], None if value is None else str(value))
            self.assertNotIn('error_code', row)
        self.assertEqual(self.db.rows('SELECT * FROM diagnostic_records'), [])

    def test_limit_preserves_legacy_slicing_and_wrapped_error_raw_text(self):
        error = RuntimeError('prefix ' + str(AppError('preferences_invalid')))
        error.diagnostic = AppError('preferences_invalid')
        set_diagnostic(self.db, 'jobs', self.rowids['jobs'], 'error', error, limit=8)
        row = self.rows('jobs', ['error'])[0]
        self.assertEqual(row['error'], str(error)[:8])
        self.assertEqual(row['error_translations']['en'], 'Invalid preferences')

    def test_corrupt_metadata_falls_back_to_raw_without_guessing(self):
        cases = [('future_error_code', '{}'), ('preferences_invalid', '{'),
                 ('preferences_invalid', '[]'), ('batch_links_invalid', '{}'),
                 ('batch_links_invalid', '{"positions": NaN}'),
                 ('preferences_invalid', '[' * 2000 + ']' * 2000),
                 ('batch_links_invalid', '{"positions": 1, "code": "bad"}')]
        for code, params in cases:
            with self.subTest(code=code, params=params):
                set_diagnostic(self.db, 'jobs', self.rowids['jobs'], 'error',
                               AppError('preferences_invalid'))
                self.db.execute('UPDATE diagnostic_records SET code=?,params_json=?', (code, params))
                row = self.rows('jobs', ['error'])[0]
                self.assertEqual(row['error'], str(AppError('preferences_invalid')))
                self.assertNotIn('error_code', row)
                self.assertNotIn('error_translations', row)

    def test_stale_snapshot_and_missing_rowid_do_not_get_metadata(self):
        self.db.execute("UPDATE jobs SET error='old provider failure'")
        snapshot = self.db.rows('SELECT rowid AS diagnostic_rowid,* FROM jobs')
        set_diagnostic(self.db, 'jobs', self.rowids['jobs'], 'error', AppError('preferences_invalid'))
        self.assertNotIn('error_code', enrich_rows(self.db, 'jobs', snapshot, ['error'])[0])
        self.assertNotIn('error_code', enrich_rows(self.db, 'jobs', self.db.rows('SELECT * FROM jobs'), ['error'])[0])

    def test_raw_update_and_metadata_rollback_together_on_serialization_failure(self):
        set_diagnostic(self.db, 'jobs', self.rowids['jobs'], 'error', AppError('preferences_invalid'))
        previous = self.db.rows('SELECT * FROM diagnostic_records')
        error = AppError('preferences_invalid', unserializable=object())
        with self.assertRaises(TypeError):
            set_diagnostic(self.db, 'jobs', self.rowids['jobs'], 'error', error)
        self.assertEqual(self.db.rows('SELECT * FROM diagnostic_records'), previous)
        self.assertEqual(self.rows('jobs', ['error'])[0]['error_code'], 'preferences_invalid')

    def test_caller_transaction_rolls_back_raw_metadata_and_other_updates(self):
        with self.assertRaisesRegex(RuntimeError, 'abort'):
            with self.db.transaction() as connection:
                connection.execute("UPDATE jobs SET state='failed'")
                write_diagnostic(connection, 'jobs', self.rowids['jobs'], 'error', AppError('preferences_invalid'))
                raise RuntimeError('abort')
        self.assertEqual(self.db.rows('SELECT state,error FROM jobs'), [{'state': 'paused', 'error': None}])
        self.assertEqual(self.db.rows('SELECT * FROM diagnostic_records'), [])

    def test_safe_identifiers_and_absent_targets(self):
        for table, field in (('events', 'message'), ('jobs; DROP TABLE jobs', 'error'),
                             ('jobs', 'state'), ('files', 'warning')):
            with self.subTest(table=table, field=field):
                with self.assertRaises(ValueError):
                    set_diagnostic(self.db, table, 1, field, AppError('preferences_invalid'))
                with self.assertRaises(ValueError):
                    enrich_rows(self.db, table, [], [field])
        self.assertEqual(set_diagnostic(self.db, 'jobs', 999, 'error', AppError('preferences_invalid')), 0)
        self.assertEqual(self.db.rows('SELECT * FROM diagnostic_records'), [])

    def test_batch_query_and_field_isolation(self):
        for field in ('error', 'warning'):
            set_diagnostic(self.db, 'jobs', self.rowids['jobs'], field, AppError('preferences_invalid'))
        with patch.object(self.db, 'rows', wraps=self.db.rows) as query:
            rows = enrich_rows(self.db, 'jobs', [dict(diagnostic_rowid=self.rowids['jobs'],
                                                    error=str(AppError('preferences_invalid')))] * 1500,
                               ['error'])
            self.assertEqual(query.call_count, 1)
        self.assertTrue(all(row['error_code'] == 'preferences_invalid' for row in rows))
        self.db.execute('UPDATE jobs SET error=NULL')
        row = self.rows('jobs', ['error', 'warning'])[0]
        self.assertNotIn('error_code', row)
        self.assertEqual(row['warning_code'], 'preferences_invalid')

    def test_install_preserves_existing_transaction(self):
        with self.assertRaisesRegex(RuntimeError, 'abort'):
            with self.db.transaction() as connection:
                connection.execute("UPDATE jobs SET state='failed'")
                install(connection)
                raise RuntimeError('abort')
        self.assertEqual(self.db.rows('SELECT state FROM jobs'), [{'state': 'paused'}])


if __name__ == '__main__':
    unittest.main()
