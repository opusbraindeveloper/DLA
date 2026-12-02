import hashlib
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

from drive_downloader.engine import Engine
from drive_downloader.errors import AppError
from drive_downloader.http_transport import HTTPPolicyError, PinnedHTTPClient
from drive_downloader.providers import DirectHTTPProvider, DropboxSharedFileProvider, ProviderRegistry
from tests.test_engine import wait_for
from tests.test_google_drive_api import response, wait_for_job
from tests.test_http_transport import answer, raw_response


LINK = 'https://www.dropbox.com/scl/fi/fixture-token/Prueba%20A.bin?rlkey=private-key&st=%2bxyz&dl=0'
DOWNLOAD = LINK[:-1] + '1'
PAYLOAD = b'exact Dropbox bytes'


class DropboxTests(unittest.TestCase):
    def test_documented_share_formats_and_opaque_identity(self):
        registry = ProviderRegistry()
        with patch.object(registry.http_client, 'open') as network:
            choice = registry.select(LINK)
            self.assertIsInstance(choice, DropboxSharedFileProvider)
            self.assertEqual(choice.download_url, DOWNLOAD)
            self.assertEqual(registry.parse(LINK), registry.parse(DOWNLOAD))
            self.assertEqual(registry.parse(LINK), registry.parse(LINK.replace('www.', '')))
            self.assertEqual(choice.name, 'Prueba A.bin')
            legacy = registry.select('https://www.dropbox.com/s/fixture-token/Old.bin?raw=1')
            self.assertEqual(legacy.download_url, 'https://www.dropbox.com/s/fixture-token/Old.bin?dl=1')
            public = json.dumps(choice.discover().to_dict())
            self.assertNotIn('fixture-token', public)
            self.assertNotIn('private-key', public)
            self.assertNotIn('%2bxyz', public)
        network.assert_not_called()

    def test_folders_ambiguous_query_paths_and_insecure_shares_fail_closed(self):
        registry = ProviderRegistry()
        for link, code in (
            ('https://www.dropbox.com/scl/fo/token/folder', 'provider_dropbox_folders_unsupported'),
            ('https://www.dropbox.com/sh/token/folder', 'provider_dropbox_folders_unsupported'),
            (LINK + '&dl=1', 'provider_dropbox_link_invalid'),
            (LINK.replace('Prueba%20A.bin', 'child%2Ffile'), 'provider_dropbox_link_invalid'),
            (LINK.replace('private-key', '%0Asecret'), 'provider_dropbox_link_invalid'),
            (LINK.replace('https:', 'http:'), 'provider_dropbox_link_invalid'),
        ):
            with self.subTest(code=code), self.assertRaises(AppError) as caught:
                registry.parse(link)
            self.assertEqual(caught.exception.code, code)
            self.assertNotIn('private-key', str(caught.exception))
        self.assertIs(type(registry.select('https://dropbox.com.example.net/s/token/file')), DirectHTTPProvider)

    def test_redirects_are_confined_before_second_connection(self):
        for host in ('downloads.dropbox.com.evil.example', 'example.org', 'localhost', 'dl.dropboxusercontent.com:80'):
            client = PinnedHTTPClient(resolver=Mock(return_value=[answer('8.8.8.8')]))
            provider = ProviderRegistry(http_client=client).select(LINK)
            connection = Mock()
            connection.getresponse.return_value = raw_response(
                status=302, headers={'Location': f'https://{host}/bytes?private=token'})
            with (patch('drive_downloader.http_transport._PinnedConnection', return_value=connection) as opened,
                  self.assertRaises(HTTPPolicyError) as caught):
                provider.open_file(provider.identity)
            self.assertEqual(opened.call_count, 1)
            connection.close.assert_called_once()
            self.assertNotIn('private', str(caught.exception))
        client = PinnedHTTPClient(resolver=Mock(return_value=[answer('8.8.8.8')]))
        provider = ProviderRegistry(http_client=client).select(LINK)
        connection = Mock()
        connection.getresponse.side_effect = [
            raw_response(status=302, headers={'Location': 'https://dl.dropboxusercontent.com/bytes?each=%2B#'}),
            raw_response(PAYLOAD)]
        scope = hashlib.sha256(b'https://dl.dropboxusercontent.com/bytes?each=%2B').hexdigest()
        with (patch('drive_downloader.http_transport._PinnedConnection', return_value=connection) as opened,
              provider.open_file(provider.identity, headers={
                  'Range': 'bytes=4-', 'If-Range': f'"dla-dropbox:{scope}:fixture"'}) as binary):
            self.assertEqual(b''.join(binary.iter_content()), PAYLOAD)
        self.assertEqual(opened.call_count, 2)
        self.assertEqual(connection.request.call_args.args, ('GET', '/bytes?each=%2B'))
        self.assertEqual(connection.request.call_args.kwargs['headers']['If-Range'], '"fixture"')

    def test_checkpoint_does_not_match_same_etag_on_rotated_download_uri(self):
        registry = ProviderRegistry()
        provider = registry.select(LINK)
        full = response(PAYLOAD, headers={'ETag': '"fixture"'})
        full.url = 'https://dl.dropboxusercontent.com/bytes?private=first'
        rotated = response(PAYLOAD[4:], status=206, headers={'ETag': '"fixture"'})
        rotated.url = 'https://dl.dropboxusercontent.com/bytes?private=second'
        legacy = response(PAYLOAD, headers={'ETag': '1771868542511528d'})
        legacy.url = rotated.url
        with patch.object(registry.http_client, 'open', side_effect=[full, rotated, legacy]) as open_url:
            saved = provider.open_file(provider.identity).headers['ETag']
            self.assertNotIn('private', saved)
            updated = provider.open_file(provider.identity, headers={'Range': 'bytes=4-', 'If-Range': saved})
            self.assertEqual(open_url.call_args.kwargs['headers'], {'Range': 'bytes=4-', 'If-Range': '"fixture"'})
            self.assertNotEqual(updated.headers['ETag'], saved)
            fresh = provider.open_file(provider.identity, headers={'Range': 'bytes=4-', 'If-Range': '"fixture"'})
            self.assertEqual(open_url.call_args.kwargs['headers'], {})
            self.assertNotIn('ETag', fresh.headers)

    def test_rotated_download_uri_forces_full_retry_before_publication(self):
        registry = ProviderRegistry()
        with tempfile.TemporaryDirectory() as directory:
            engine = Engine(Path(directory) / 'state.db', registry)
            try:
                job = engine.create(LINK, directory)
                wait_for_job(engine, job, 'ready')
                engine.action(job['id'], 'start')
                row, = engine.db.rows('SELECT * FROM files')
                destination = Path(job['destination'])
                (destination / f".gdd-{row['id']}.part").write_bytes(PAYLOAD[:4])
                previous_url = 'https://dl.dropboxusercontent.com/bytes?revision=previous'
                scope = hashlib.sha256(previous_url.encode()).hexdigest()
                engine.db.execute('UPDATE files SET size=?,bytes=4,prefix_hash=?,etag=? WHERE id=?',
                                  (len(PAYLOAD), hashlib.sha256(PAYLOAD[:4]).hexdigest(),
                                   f'"dla-dropbox:{scope}:fixture"', row['id']))
                updated_bytes = b'!' * len(PAYLOAD)
                next_200 = response(updated_bytes, headers={'ETag': '"fixture"', 'Content-Length': str(len(PAYLOAD))})
                next_200.url = 'https://dl.dropboxusercontent.com/bytes?revision=updated'
                next_206 = response(updated_bytes[4:], status=206, headers={
                    'ETag': '"fixture"', 'Content-Range': f'bytes 4-{len(PAYLOAD)-1}/{len(PAYLOAD)}'})
                next_206.url = next_200.url
                final = destination / row['path']
                with patch.object(registry.http_client, 'open', side_effect=[next_206, next_200]) as open_url:
                    for status in (206, 200):
                        row, = engine.db.rows('SELECT * FROM files')
                        engine.active[row['id']] = {'job_id': job['id'], 'bytes': row['bytes'],
                                                     'size': row['size'], 'speed': 0}
                        engine._worker(engine.get(job['id']), row)
                        if status == 206:
                            self.assertFalse(final.exists())
                            self.assertEqual(engine.db.rows('SELECT bytes,etag,prefix_hash FROM files'),
                                             [{'bytes': 0, 'etag': None, 'prefix_hash': None}])
                    self.assertEqual(open_url.call_args_list[0].kwargs['headers']['Range'], 'bytes=4-')
                    self.assertNotIn('Range', open_url.call_args_list[1].kwargs['headers'])
                self.assertEqual(final.read_bytes(), updated_bytes)
            finally:
                engine.close()

    def test_new_engine_plan_queue_restart_and_exact_range(self):
        with tempfile.TemporaryDirectory() as work:
            root = Path(work)
            database = root / 'state.db'
            registry = ProviderRegistry()
            engine = Engine(database, registry)
            cut = 5
            try:
                with patch.object(registry.http_client, 'open') as open_url:
                    job = engine.create(LINK, work)
                    wait_for_job(engine, job, 'ready')
                    self.assertEqual(engine.create(DOWNLOAD, work)['id'], job['id'])
                    data = engine.download_plan(job['id']).to_dict()
                    self.assertEqual((data['provider'], data['access_mode']), ('dropbox', 'link'))
                    self.assertEqual(data['items'][0]['relative_path'], 'Prueba A.bin')
                    self.assertNotIn('private-key', json.dumps(data))
                open_url.assert_not_called()
                headers = {'Content-Length': str(len(PAYLOAD)), 'ETag': '"fixture"'}
                initial = response(PAYLOAD, headers=headers)
                initial.url = 'https://dl.dropboxusercontent.com/bytes'

                def chunks(_chunk_size):
                    yield PAYLOAD[:cut]
                    engine.action(job['id'], 'pause')
                    yield PAYLOAD[cut:]

                initial.iter_content = chunks
                with patch.object(registry.http_client, 'open', return_value=initial) as open_url:
                    engine.start()
                    engine.action(job['id'], 'start')
                    wait_for_job(engine, job, 'paused')
                    wait_for(lambda: not engine.active)
                self.assertEqual(open_url.call_args.args, (DOWNLOAD,))
                saved, = engine.db.rows('SELECT id,bytes,prefix_hash FROM files WHERE job_id=?', (job['id'],))
                self.assertEqual(saved['bytes'], cut)
                self.assertEqual(saved['prefix_hash'], hashlib.sha256(PAYLOAD[:cut]).hexdigest())
                part = Path(job['destination']) / f".gdd-{saved['id']}.part"
                inode = part.stat().st_ino
            finally:
                engine.close()
            engine = Engine(database, registry)
            try:
                partial = response(PAYLOAD[cut:], status=206, headers={
                    'Content-Length': str(len(PAYLOAD) - cut), 'ETag': '"fixture"',
                    'Content-Range': f'bytes {cut}-{len(PAYLOAD)-1}/{len(PAYLOAD)}'})
                partial.url = initial.url
                with patch.object(registry.http_client, 'open', return_value=partial) as open_url:
                    engine.start()
                    engine.action(job['id'], 'resume')
                    wait_for_job(engine, job, 'completed')
                self.assertEqual(open_url.call_args.args, (DOWNLOAD,))
                self.assertEqual(open_url.call_args.kwargs['headers']['Range'], f'bytes={cut}-')
                out = Path(job['destination']) / 'Prueba A.bin'
                self.assertEqual((out.read_bytes(), out.stat().st_ino), (PAYLOAD, inode))
                self.assertFalse(part.exists())
            finally:
                engine.close()

    def test_http_legacy_root_keeps_original_adapter_and_bytes(self):
        with tempfile.TemporaryDirectory() as work:
            registry = ProviderRegistry()
            engine = Engine(Path(work) / 'state.db', registry)
            direct = DirectHTTPProvider(LINK, registry.http_client)
            try:
                with patch.object(registry, 'parse', side_effect=direct.parse):
                    old = engine.create(LINK, work)
                wait_for_job(engine, old, 'ready')
                self.assertEqual(engine.download_plan(old['id']).provider, 'http')
                new = engine.create(LINK, work)
                wait_for_job(engine, new, 'ready')
                self.assertNotEqual(old['id'], new['id'])
                self.assertEqual(engine.download_plan(new['id']).provider, 'dropbox')
                self.assertEqual([row['id'] for row in engine.match_source(DOWNLOAD)], [new['id']])
                with patch.object(registry.http_client, 'open', return_value=response(PAYLOAD)) as open_url:
                    engine.start()
                    engine.action(old['id'], 'start')
                    wait_for_job(engine, old, 'completed')
                self.assertEqual(open_url.call_args.args, (LINK,))
                self.assertNotIn('redirect_policy', open_url.call_args.kwargs)
                self.assertEqual((Path(old['destination']) / direct.name).read_bytes(), PAYLOAD)
            finally:
                engine.close()

    def test_denied_missing_and_preview_never_publish_files(self):
        for status, mime, code in (
            (403, 'application/octet-stream', 'provider_dropbox_download_restricted'),
            (410, 'application/octet-stream', 'provider_dropbox_file_unavailable'),
            (200, 'text/html; charset=utf-8', 'provider_dropbox_download_restricted'),
            (200, 'application/octet-stream', 'provider_dropbox_download_restricted'),
        ):
            with self.subTest(status=status, mime=mime), tempfile.TemporaryDirectory() as work:
                registry = ProviderRegistry()
                engine = Engine(Path(work) / 'state.db', registry)
                try:
                    job = engine.create(LINK, work)
                    wait_for_job(engine, job, 'ready')
                    with patch.object(registry.http_client, 'open', return_value=response(
                            b'<html>no access</html>', status=status, headers={'Content-Type': mime})):
                        engine.start()
                        engine.action(job['id'], 'start')
                        wait_for_job(engine, job, 'failed')
                    self.assertEqual(engine.files(job['id'])['items'][0]['error_code'], code)
                    self.assertFalse((Path(job['destination']) / 'Prueba A.bin').exists())
                finally:
                    engine.close()


if __name__ == '__main__':
    unittest.main()
