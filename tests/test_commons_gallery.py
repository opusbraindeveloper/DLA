import hashlib
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from urllib.parse import parse_qs, urlsplit

from drive_downloader.commons_gallery import API, CommonsGalleryProvider
from drive_downloader.engine import Engine
from drive_downloader.errors import AppError
from drive_downloader.http_transport import validate_url
from drive_downloader.provider import ProviderTemporaryError
from drive_downloader.providers import ProviderRegistry
from tests.test_google_drive_api import response, wait_for_job


CATEGORY = 'https://commons.wikimedia.org/wiki/Category:Fixture_images'
ORIGINALS = 'https://upload.wikimedia.org/wikipedia/commons/1/1a/'
ASSETS = {1: ('First.png', b'first exact bytes', 'image/png'),
          2: ('Second.jpg', b'second exact original bytes', 'image/jpeg'),
          3: ('Audio.ogg', b'audio bytes', 'audio/ogg')}


class FixtureClient:
    validate_url = staticmethod(validate_url)

    def __init__(self):
        self.assets = dict(ASSETS)
        self.binary = []
        self.requests = []
        self.repeat_cursor = False
        self.override = None
        self.older_revisions = False
        self.wrong_binary = False
        self.attribute_urls = False
        self.etag = '"v1"'

    def open(self, url, headers=None, *, redirect_policy=None):
        self.requests.append(url)
        if url.startswith(ORIGINALS):
            redirect_policy(url)
            self.binary.append((url, headers))
            name = url.rsplit('/', 1)[-1]
            _, body, mime = next(entry for entry in self.assets.values() if entry[0] == name)
            if self.wrong_binary:
                body = b'!' * len(body)
            mime_headers = {'Content-Type': mime}
            if self.etag is not None:
                mime_headers['ETag'] = self.etag
            requested = (headers or {}).get('Range')
            if requested:
                offset = int(requested.removeprefix('bytes=').rstrip('-'))
                assert headers.get('If-Range') == ('"v1"' if self.etag == '"v1"' else None)
                mime_headers['Content-Range'] = f'bytes {offset}-{len(body)-1}/{len(body)}'
                mime_headers['Content-Length'] = str(len(body) - offset)
                return response(body[offset:], status=206, headers=mime_headers)
            return response(body, headers={**mime_headers, 'Content-Length': str(len(body))})
        if not url.startswith(API + '?'):
            raise AssertionError('Unexpected fixture request')
        if self.override is not None:
            return self.override
        params = parse_qs(urlsplit(url).query)
        if 'list' in params:
            current = params.get('cmcontinue')
            ids = [] if self.repeat_cursor and current else [2, 3] if current else [1]
            result = {'query': {'categorymembers': [{'pageid': i, 'ns': 6} for i in ids]}}
            if not current or self.repeat_cursor:
                result['continue'] = {'continue': '-||', 'cmcontinue': 'file|next'}
        else:
            ids = [int(item) for item in params['pageids'][0].split('|')]
            result = {'query': {'pages': [self.metadata(i) for i in ids]}}
            if self.older_revisions and len(ids) == 1:
                result['continue'] = {'continue': '||', 'iistart': '2010-02-03T04:05:06Z'}
        return response(json.dumps(result).encode(), headers={'Content-Type': 'application/json; charset=utf-8'})

    def metadata(self, page_id):
        name, raw, mime = self.assets[page_id]
        url = ORIGINALS + name
        if self.attribute_urls:
            url += '?utm_content=original&utm_source=commons.wikimedia.org&utm_campaign=imageinfo'
        return {'pageid': page_id, 'title': 'File:' + name, 'ns': 6,
                'imageinfo': [{'url': url, 'size': len(raw), 'mime': mime,
                               'sha1': hashlib.sha1(raw).hexdigest()}]}


class CommonsGalleryTests(unittest.TestCase):
    def setUp(self):
        self.client = FixtureClient()
        self.registry = ProviderRegistry(http_client=self.client)
        self.provider = self.registry.select(CATEGORY)

    def test_recognition_is_local_and_keeps_prior_http_projects(self):
        self.assertIsInstance(self.provider, CommonsGalleryProvider)
        self.assertEqual(self.provider.parse(CATEGORY.replace('Category:', 'Category%3A'))['kind'], 'folder')
        self.assertEqual(self.registry.select_saved(CATEGORY, lambda _: True).provider_id, 'http')
        self.assertEqual(self.registry.select(CATEGORY.replace('Category:', 'File:')).provider_id, 'http')
        for bad in (CATEGORY + '?action=edit', CATEGORY.replace('https:', 'http:')):
            with self.assertRaises(AppError):
                self.registry.select(bad)
        self.assertEqual(self.client.requests, [])

    def test_category_selection_saves_one_original_after_reopen(self):
        self.client.attribute_urls = True
        with TemporaryDirectory() as directory:
            root = Path(directory)
            path = root / 'tasks.db'
            engine = Engine(path, self.registry)
            try:
                job = engine.create(CATEGORY, str(root))
                wait_for_job(engine, job, 'ready')
                rows = engine.db.rows('SELECT id,path,source_id,size FROM files ORDER BY id')
                self.assertEqual([item['path'] for item in rows], ['First.png', 'Second.jpg'])
                self.assertEqual([item['size'] for item in rows], [len(ASSETS[1][1]), len(ASSETS[2][1])])
                self.assertEqual(self.client.binary, [])
                engine.set_selection(job['id'], {'file_ids': [rows[0]['id']], 'selected': False})
                plan = engine.download_plan(job['id']).to_dict()
                self.assertEqual(plan['provider'], 'wikimedia-commons')
                self.assertNotIn(ORIGINALS, json.dumps(plan))
                prefix = ASSETS[2][1][:6]
                (Path(job['destination']) / f'.gdd-{rows[1]["id"]}.part').write_bytes(prefix)
                engine.db.execute('UPDATE files SET bytes=?,prefix_hash=?,etag=? WHERE id=?',
                                  (len(prefix), hashlib.sha256(prefix).hexdigest(), '"v1"', rows[1]['id']))
            finally:
                engine.close()

            self.client.older_revisions = True
            engine = Engine(path, self.registry)
            try:
                engine.start()
                engine.action(job['id'], 'start')
                wait_for_job(engine, job, 'completed')
                target = Path(job['destination'])
                self.assertEqual((target / 'Second.jpg').read_bytes(), ASSETS[2][1])
                self.assertEqual([path.name for path in target.iterdir()], ['Second.jpg'])
                self.assertEqual([url for url, _ in self.client.binary], [ORIGINALS + 'Second.jpg'])
                self.assertEqual(self.client.binary[0][1]['Range'], 'bytes=6-')
                self.assertIn('DownLoadAnything', self.client.binary[0][1]['User-Agent'])
                self.assertEqual(engine.db.rows('SELECT verification FROM files WHERE id=?', (rows[1]['id'],)),
                                 [{'verification': 'source-sha1'}])
                self.assertEqual(engine.jobs()[0]['provider'], 'wikimedia-commons')
                self.assertIsNotNone(engine.jobs()[0]['redownload_version'])
            finally:
                engine.close()

    def test_unquoted_etag_resumes_only_durable_revision_prefix(self):
        self.client.etag = '73a6a66e4f8eb589eded4c5ab03ba617'
        with TemporaryDirectory() as directory:
            path = Path(directory) / 'tasks.db'
            engine = Engine(path, self.registry)
            try:
                job = engine.create(CATEGORY, directory)
                wait_for_job(engine, job, 'ready')
                first, second = engine.db.rows('SELECT id,path FROM files ORDER BY id')
                engine.set_selection(job['id'], {'file_ids': [second['id']], 'selected': False})
                destination = Path(job['destination'])
                prefix = ASSETS[1][1][:6]
                (destination / f'.gdd-{first["id"]}.part').write_bytes(prefix + b'undurable')
                engine.db.execute('UPDATE files SET bytes=?,prefix_hash=? WHERE id=?',
                                  (len(prefix), hashlib.sha256(prefix).hexdigest(), first['id']))
            finally:
                engine.close()
            engine = Engine(path, self.registry)
            try:
                engine.start()
                engine.action(job['id'], 'start')
                wait_for_job(engine, job, 'completed')
                self.assertEqual((destination / first['path']).read_bytes(), ASSETS[1][1])
                (url, headers), = self.client.binary
                self.assertEqual(url, ORIGINALS + first['path'])
                self.assertEqual(headers['Range'], 'bytes=6-')
                self.assertNotIn('If-Range', headers)
                self.assertEqual(engine.db.rows('SELECT verification,etag FROM files WHERE id=?', (first['id'],)),
                                 [{'verification': 'source-sha1', 'etag': None}])
            finally:
                engine.close()

    def test_refresh_applies_new_revision_without_losing_selection_or_old_bytes(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            engine = Engine(root / 'tasks.db', self.registry)
            try:
                job = engine.create(CATEGORY, directory)
                job_id = job['id']
                wait_for_job(engine, job, 'ready')
                first, second = engine.db.rows('SELECT id,path,source_id FROM files ORDER BY id')
                engine.set_selection(job_id, {'file_ids': [second['id']], 'selected': False})
                engine.start()
                engine.action(job_id, 'start')
                wait_for_job(engine, job, 'completed')

                destination = Path(job['destination'])
                prefix = ASSETS[2][1][:6]
                (destination / f'.gdd-{second["id"]}.part').write_bytes(prefix)
                engine.db.execute('UPDATE files SET bytes=?,prefix_hash=?,etag=? WHERE id=?',
                                  (len(prefix), hashlib.sha256(prefix).hexdigest(), '"v1"', second['id']))

                new_first = b'!' * len(ASSETS[1][1])
                new_second = b'?' * len(ASSETS[2][1])
                self.client.assets[1] = ('First.png', new_first, 'image/png')
                self.client.assets[2] = ('Second.jpg', new_second, 'image/jpeg')
                engine.refresh_index(job_id)
                wait_for_job(engine, job, 'ready')

                rows = engine.db.rows('SELECT id,path,source_id,state,selected FROM files WHERE retired=0 ORDER BY path')
                self.assertEqual(len(rows), 2)
                revised_first, revised_second = rows
                self.assertEqual(revised_first['source_id'], '1:' + hashlib.sha1(new_first).hexdigest())
                self.assertEqual(revised_second['source_id'], '2:' + hashlib.sha1(new_second).hexdigest())
                self.assertEqual((revised_first['selected'], revised_first['state']), (1, 'pending'))
                self.assertEqual((revised_second['id'], revised_second['selected'], revised_second['state']),
                                 (second['id'], 0, 'pending'))
                checkpoint, = engine.db.rows('SELECT bytes,prefix_hash,etag FROM files WHERE id=?', (second['id'],))
                self.assertEqual(checkpoint, {'bytes': 0, 'prefix_hash': None, 'etag': None})
                original = destination / first['path']
                self.assertEqual(original.read_bytes(), ASSETS[1][1])
                self.assertEqual(engine.db.rows('SELECT retired FROM files WHERE id=?', (first['id'],)),
                                 [{'retired': 1}])

                engine.action(job_id, 'start')
                wait_for_job(engine, job, 'completed')
                self.assertEqual(original.read_bytes(), ASSETS[1][1])
                self.assertEqual((Path(job['destination']) / revised_first['path']).read_bytes(), new_first)
                self.assertEqual([url for url, _ in self.client.binary], [ORIGINALS + 'First.png'] * 2)

                engine.set_selection(job_id, {'file_ids': [second['id']], 'selected': True})
                engine.action(job_id, 'start')
                wait_for_job(engine, job, 'completed')
                self.assertNotIn('Range', self.client.binary[-1][1])
                self.assertEqual((destination / revised_second['path']).read_bytes(), new_second)
            finally:
                engine.close()

    def test_changed_image_refuses_binary_and_reports_refresh(self):
        file_id = self.provider.list_folder(self.provider.identity)['entries'][0]['id']
        self.client.assets[1] = ('First.png', b'different source bytes', 'image/png')
        with self.assertRaises(AppError) as changed:
            self.provider.open_file(file_id)
        self.assertEqual(changed.exception.code, 'provider_commons_asset_changed')
        self.assertEqual(self.client.binary, [])

    def test_duplicate_cursor_and_nonoriginal_targets_fail_before_transfer(self):
        self.client.repeat_cursor = True
        with self.assertRaises(AppError) as invalid:
            self.provider.list_folder(self.provider.identity)
        self.assertEqual(invalid.exception.code, 'provider_commons_metadata_invalid')
        for target in (ORIGINALS.replace('/commons/', '/commons/thumb/') + 'First.png',
                       ORIGINALS.replace('upload.wikimedia.org', 'elsewhere.example') + 'First.png'):
            with self.assertRaises(AppError):
                self.provider._original_url(target)
        self.assertEqual(self.client.binary, [])

    def test_only_exact_api_attribution_is_removed_and_never_accepted_on_redirects(self):
        query = '?utm_source=commons.wikimedia.org&utm_campaign=imageinfo&utm_content=original'
        original = ORIGINALS + 'First.png'
        self.assertEqual(self.provider._original_url(original + query, from_metadata=True), original)
        with self.assertRaises(AppError):
            self.provider._original_url(original + query)
        for bad in ('?download=1', query + '&utm_content=original',
                    query.replace('imageinfo', 'other'), query.replace('original', 'thumb'),
                    query + '&', query + '&='):
            with self.subTest(bad=bad):
                with self.assertRaises(AppError):
                    self.provider._original_url(original + bad, from_metadata=True)

    def test_deferred_metadata_preserves_retry_after(self):
        self.client.override = response(b'', status=429, headers={'Retry-After': '95'})
        with self.assertRaises(ProviderTemporaryError) as deferred:
            self.provider.list_folder(self.provider.identity)
        self.assertEqual(deferred.exception.retry_after, 95)

    def test_same_size_wrong_suffix_is_discarded_before_full_retry(self):
        self.client.etag = None
        self.client.wrong_binary = True
        with TemporaryDirectory() as directory:
            root = Path(directory)
            engine = Engine(root / 'tasks.db', self.registry)
            try:
                job = engine.create(CATEGORY, str(root))
                wait_for_job(engine, job, 'ready')
                engine.action(job['id'], 'start')
                row = engine.db.rows("SELECT * FROM files WHERE path='First.png'")[0]
                prefix = ASSETS[1][1][:6]
                destination = Path(job['destination'])
                (destination / f'.gdd-{row["id"]}.part').write_bytes(prefix)
                engine.db.execute('UPDATE files SET bytes=?,prefix_hash=? WHERE id=?',
                                  (len(prefix), hashlib.sha256(prefix).hexdigest(), row['id']))
                row = engine.db.rows('SELECT * FROM files WHERE id=?', (row['id'],))[0]
                engine.active[row['id']] = {'job_id': job['id'], 'bytes': 0, 'size': row['size'], 'speed': 0}
                engine._worker(engine.get(job['id']), row)
                self.assertEqual(self.client.binary[-1][1]['Range'], 'bytes=6-')
                self.assertFalse((destination / 'First.png').exists())
                item = engine.db.rows('SELECT state,bytes,prefix_hash,etag FROM files WHERE id=?', (row['id'],))[0]
                self.assertEqual(item, {'state': 'pending', 'bytes': 0, 'prefix_hash': None, 'etag': None})
                self.assertEqual(engine.db.rows("SELECT code FROM diagnostic_records WHERE table_name='files' AND row_id=?",
                                                (row['id'],)), [{'code': 'transfer_sha1_mismatch'}])
                self.client.wrong_binary = False
                row = engine.db.rows('SELECT * FROM files WHERE id=?', (row['id'],))[0]
                engine.active[row['id']] = {'job_id': job['id'], 'bytes': 0, 'size': row['size'], 'speed': 0}
                engine._worker(engine.get(job['id']), row)
                self.assertNotIn('Range', self.client.binary[-1][1])
                self.assertEqual((destination / 'First.png').read_bytes(), ASSETS[1][1])
            finally:
                engine.close()
