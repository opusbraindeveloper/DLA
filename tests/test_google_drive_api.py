import hashlib
import io
import json
from pathlib import Path
import tempfile
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import requests

from drive_downloader.engine import Engine
from drive_downloader.drive_acceptance import reconcile
from drive_downloader.__main__ import _open_engine
from drive_downloader.google_drive_api import GoogleDriveAPI, read_drive_api_key
from drive_downloader.provider import ProviderError, ProviderTemporaryError
from drive_downloader.providers import ProviderRegistry


ROOT = 'public_root_001'
CHILD = 'public_child_001'
FILE = 'public_file_001'
KEY = 'fixtureKeyOnlyNeverSent1234567890'
RESOURCE_KEY = 'folder_resource_key'
FOLDER = 'application/vnd.google-apps.folder'
SOURCE = f'https://drive.google.com/drive/folders/{ROOT}?resourcekey={RESOURCE_KEY}'


def response(data, *, status=200, headers=None):
    result = requests.Response()
    result.status_code = status
    result.headers.update(headers or {})
    result.raw = io.BytesIO(data)
    return result


def metadata(data, *, status=200, headers=None):
    return response(json.dumps(data).encode(), status=status, headers=headers)


def page(files=(), **values):
    return {'kind': 'drive#fileList', 'files': list(files), **values}


def file(ident=FILE, name='data.bin', **values):
    return {'id': ident, 'name': name, 'mimeType': 'application/octet-stream', **values}


def write_manifest(path, entries):
    with path.open('w', encoding='utf-8') as stream:
        stream.write(json.dumps({'schema_version': 1, 'root_id': ROOT}) + '\n')
        for entry in entries:
            stream.write(json.dumps(entry, ensure_ascii=False) + '\n')


def wait_for_job(engine, job, state):
    deadline = time.monotonic() + 30
    while time.monotonic() < deadline:
        current = engine.get(job['id'])
        if current['state'] == state and job['id'] not in engine.indexing:
            return
        if current['state'] == 'failed':
            break
        time.sleep(0.02)
    raise AssertionError(engine.get(job['id']))


class MemorySession(requests.Session):
    def __init__(self, reply):
        super().__init__()
        self.reply = reply
        self.calls = []

    def get(self, url, **options):
        self.calls.append((url, options))
        return self.reply(url, options['params'])


class DriveAPITests(unittest.TestCase):
    def provider(self, *pages):
        replies = iter((metadata({'id': ROOT, 'name': 'Corpus', 'mimeType': FOLDER}), *pages))
        session = MemorySession(lambda url, params: next(replies))
        return GoogleDriveAPI(KEY, metadata_session_factory=lambda: session), session

    def test_pagination_preserves_keys_and_integrity_metadata(self):
        digest = hashlib.sha256(b'abc').hexdigest()
        provider, session = self.provider(
            metadata(page(nextPageToken='empty-page-next')),
            metadata(page([file(resourceKey='binary_key', size='3', sha256Checksum=digest.upper())],
                          nextPageToken='last-page')),
            metadata(page([dict(file(CHILD, 'Nested', resourceKey='nested_key'), mimeType=FOLDER)])))
        result = provider.list_folder(ROOT, RESOURCE_KEY)
        self.assertEqual(result['name'], 'Corpus')
        self.assertTrue(result['complete'])
        self.assertEqual([(item['id'], item['kind'], item['resource_key'], item['source_sha256'])
                          for item in result['entries']],
                         [(FILE, 'file', 'binary_key', digest), (CHILD, 'folder', 'nested_key', None)])
        self.assertFalse(session.trust_env)
        self.assertEqual([args['params'].get('pageToken') for _, args in session.calls],
                         [None, None, 'empty-page-next', 'last-page'])
        for url, args in session.calls:
            self.assertTrue(url.startswith('https://www.googleapis.com/drive/v3/files'))
            self.assertNotIn(KEY, url)
            self.assertEqual(args['headers']['X-Goog-Api-Key'], KEY)
            self.assertEqual(args['headers']['X-Goog-Drive-Resource-Keys'], f'{ROOT}/{RESOURCE_KEY}')
            self.assertFalse(args['allow_redirects'])

    def test_incomplete_repeated_duplicate_and_redirect_fail_closed(self):
        for replies, code in (
            ((metadata(page([file()], incompleteSearch=True)),), 'provider_drive_api_listing_incomplete'),
            ((metadata(page(nextPageToken='same')), metadata(page(nextPageToken='same'))),
             'provider_drive_api_listing_incomplete'),
            ((metadata(page([file()], nextPageToken='second')), metadata(page([file()]))),
             'provider_drive_api_listing_incomplete'),
            ((metadata(page(), status=302, headers={'Location': 'https://elsewhere.invalid'}),
              ), 'provider_drive_api_http'),
        ):
            with self.subTest(code=code):
                provider, session = self.provider(*replies)
                with self.assertRaises(ProviderError) as failure:
                    provider.list_folder(ROOT)
                self.assertEqual(failure.exception.diagnostic.code, code)
                self.assertEqual(len(session.calls), len(replies) + 1)

    def test_quota_is_deferred_and_access_denial_is_terminal(self):
        for reason, temporary in (('rateLimitExceeded', True), ('insufficientFilePermissions', False)):
            provider, _ = self.provider(metadata({'error': {'errors': [{'reason': reason}]}},
                                                 status=403, headers={'Retry-After': '72'}))
            with self.assertRaises(ProviderError) as failure:
                provider.list_folder(ROOT, RESOURCE_KEY)
            self.assertEqual(isinstance(failure.exception, ProviderTemporaryError), temporary)
            self.assertNotIn(RESOURCE_KEY, str(failure.exception))
            self.assertNotIn(KEY, str(failure.exception))
            if temporary:
                self.assertEqual(failure.exception.retry_after, 72)

    def test_key_file_permission_ownership_and_symlink_checks(self):
        with tempfile.TemporaryDirectory() as directory:
            key = Path(directory) / 'key'
            key.write_text(KEY + '\n')
            key.chmod(0o600)
            self.assertEqual(read_drive_api_key(key), KEY)
            link = key.with_name('link')
            link.symlink_to(key)
            with self.assertRaises(ProviderError):
                read_drive_api_key(link)
            key.chmod(0o644)
            with self.assertRaises(ProviderError):
                read_drive_api_key(key)

    def test_launch_configuration_routes_only_folder_metadata_to_drive_v3(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            key = root / 'api-key'
            key.write_text(KEY + '\n')
            key.chmod(0o600)
            args = SimpleNamespace(data_dir=root, enable_supervised_dash=False, drive_api_key_file=key)
            engine = _open_engine(args, notifications=False)
            try:
                self.assertIsInstance(engine.provider.select(SOURCE), GoogleDriveAPI)
                direct = engine.provider.select('https://example.com/archive.zip')
                self.assertEqual(direct.provider_id, 'http')
                public_file = engine.provider.select(f'https://drive.google.com/file/d/{FILE}/view')
                self.assertEqual(public_file.parse(f'https://drive.google.com/file/d/{FILE}/view')['kind'], 'file')
            finally:
                engine.close()


class DriveAPIEngineTests(unittest.TestCase):
    def test_nested_paginated_20001_metadata_and_one_verified_selected_download(self):
        payload = b'fixture bytes'
        digest = hashlib.sha256(payload).hexdigest()
        count = 20001

        def reply(url, params):
            if url.endswith('/' + ROOT):
                return metadata(dict(file(ROOT, 'Corpus'), mimeType=FOLDER))
            if url.endswith('/' + CHILD):
                return metadata(dict(file(CHILD, 'Nested'), mimeType=FOLDER))
            if params['q'].startswith(f"'{ROOT}'"):
                return metadata(page([dict(file(CHILD, 'Nested', resourceKey='nested_key'), mimeType=FOLDER)]))
            self.assertEqual(params['q'], f"'{CHILD}' in parents and trashed = false")
            start = int(params.get('pageToken', '0'))
            end = min(start + params['pageSize'], count)
            cursor = {'nextPageToken': str(end)} if end < count else {}
            return metadata(page((file(f'payload_{index:06}', f'{index:06}.bin', size=str(len(payload)),
                sha256Checksum=digest, resourceKey='download_key') for index in range(start, end)), **cursor))

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            session = MemorySession(reply)
            provider = GoogleDriveAPI(KEY, metadata_session_factory=lambda: session)
            engine = Engine(root / 'state.db', ProviderRegistry(drive=provider))
            try:
                job = engine.create(SOURCE, str(root))
                wait_for_job(engine, job, 'ready')
                rows = engine.db.rows('SELECT id,source_id,path,source_sha256 FROM files ORDER BY id')
                self.assertEqual(len(rows), count)
                for index, row in enumerate(rows):
                    self.assertEqual((row['path'], row['source_sha256']),
                                     (f'Nested/{index:06}.bin', digest))
                self.assertEqual(len(session.calls), 204)
                self.assertEqual(session.calls[-1][1]['headers']['X-Goog-Drive-Resource-Keys'],
                                 f'{CHILD}/nested_key')
                self.assertNotIn(KEY, '\n'.join(engine.db.conn.iterdump()))
                engine.set_selection(job['id'], {'folder': '', 'selected': False})
                engine.set_selection(job['id'], {'file_ids': [rows[-1]['id']], 'selected': True})
                with patch.object(provider, 'open_file', return_value=response(payload, headers={
                    'Content-Type': 'application/octet-stream', 'Content-Length': str(len(payload))})) as binary:
                    engine.start()
                    engine.action(job['id'], 'start')
                    wait_for_job(engine, job, 'completed')
                self.assertEqual(binary.call_args.args, (rows[-1]['source_id'], 'download_key'))
                actual = Path(job['destination']) / rows[-1]['path']
                self.assertEqual(actual.read_bytes(), payload)
                proof = engine.db.rows('SELECT verification,local_hash FROM files WHERE id=?', (rows[-1]['id'],))
                self.assertEqual(proof, [{'verification': 'source-sha256', 'local_hash': digest}])
            finally:
                engine.close()
            manifest = root / 'expected.jsonl'
            write_manifest(manifest, [
                {'id': CHILD, 'parent_id': ROOT, 'kind': 'folder', 'name': 'Nested'},
                *({'id': f'payload_{index:06}', 'parent_id': CHILD, 'kind': 'file',
                   'name': f'{index:06}.bin', 'size': len(payload), 'sha256': digest}
                  for index in range(count)),
            ])
            report = reconcile(root / 'state.db', job['id'], manifest)
            self.assertTrue(report['meets_binary_count'])
            self.assertEqual(report['expected_binary_files'], count)
            self.assertEqual(report['discovered_entries'], count + 1)
            self.assertEqual(report['binary_files_verified'], 1)
            self.assertFalse(report['inventory_and_bytes_reconciled'])
            self.assertEqual(report['differences'], {'expected_file_not_completed': count - 1})

    def test_restriction_after_indexing_blocks_bytes_and_can_be_reconciled(self):
        restricted = False

        def reply(url, params):
            if url.endswith('/' + ROOT):
                return metadata(dict(file(ROOT, 'Corpus'), mimeType=FOLDER))
            return metadata(page([file(capabilities={'canDownload': not restricted})]))

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            session = MemorySession(reply)
            provider = GoogleDriveAPI(KEY, metadata_session_factory=lambda: session)
            engine = Engine(root / 'state.db', ProviderRegistry(drive=provider))
            try:
                job = engine.create(SOURCE, str(root))
                wait_for_job(engine, job, 'ready')
                restricted = True
                engine.refresh_index(job['id'])
                wait_for_job(engine, job, 'ready')
                rows = engine.db.rows('SELECT state,source_status,selected FROM files')
                self.assertEqual(rows, [{'state': 'skipped', 'source_status': 'unsupported', 'selected': 1}])
                self.assertEqual(engine.get_selection(job['id'])['selected_files'], 0)
                self.assertEqual(engine.db.rows("SELECT code FROM diagnostic_records WHERE table_name='files'"),
                                 [{'code': 'provider_drive_api_download_restricted'}])
                restricted = False
                engine.refresh_index(job['id'])
                wait_for_job(engine, job, 'ready')
                rows = engine.db.rows('SELECT state,source_status,selected,error FROM files')
                self.assertEqual(rows, [{'state': 'pending', 'source_status': 'new', 'selected': 1, 'error': None}])
            finally:
                engine.close()
