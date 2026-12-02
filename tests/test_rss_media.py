"""RSS collection projection, selection and transfer with a memory transport."""
import hashlib
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from xml.sax.saxutils import quoteattr

from drive_downloader.engine import Engine
from drive_downloader.errors import AppError
from drive_downloader.http_transport import validate_url
from drive_downloader.provider import ProviderTemporaryError
from drive_downloader.providers import ProviderRegistry
from tests.test_google_drive_api import response, wait_for_job


FEED = 'https://publisher.example/show.rss'
MEDIA = 'https://cdn.example/'
EPISODE = b'original episode bytes'


def item(guid, title, url, length, mime='audio/mpeg'):
    return (f'<item><guid>{guid}</guid><title>{title}</title>'
            f'<enclosure url={quoteattr(url)} length="{length}" type="{mime}" /></item>')


def feed(*items):
    return ('<?xml version="1.0" encoding="UTF-8"?>'
            '<rss version="2.0"><channel><title>Owned fixture</title>'
            + ''.join(items) + '</channel></rss>').encode()


class FixtureTransport:
    validate_url = staticmethod(validate_url)

    def __init__(self):
        self.requests = []
        self.send_feed = None
        self.url = MEDIA + 'old.mp3?fixture=old'
        self.body = b''
        self.media_mime = 'audio/mpeg'
        self.declared_size = len(EPISODE)

    def episodes(self):
        return feed(item('episode-1', 'One', MEDIA + 'one.mp3', 6),
                    item('episode-2', 'Two', self.url, self.declared_size),
                    item('cover', 'Cover', MEDIA + 'cover.png', 5, 'image/png'))

    def open(self, url, headers=None):
        self.requests.append((url, headers))
        if url == FEED:
            if self.send_feed is not None:
                return self.send_feed
            return response(self.episodes(), headers={'Content-Type': 'application/rss+xml'})
        assert url == self.url, url
        assert self.body
        fields = {'Content-Type': self.media_mime, 'ETag': '"stable"'}
        if (headers or {}).get('Range'):
            offset = int(headers['Range'].removeprefix('bytes=').rstrip('-'))
            assert headers['If-Range'] == '"stable"'
            fields['Content-Range'] = f'bytes {offset}-{len(self.body)-1}/{len(self.body)}'
            content = self.body[offset:]
            status = 206
        else:
            content, status = self.body, 200
        fields['Content-Length'] = str(len(content))
        return response(content, status=status, headers=fields)


class RSSMediaTests(unittest.TestCase):
    def setUp(self):
        self.transport = FixtureTransport()
        self.registry = ProviderRegistry(http_client=self.transport)
        self.provider = self.registry.select(FEED)

    def test_local_recognition_and_legacy_http_route(self):
        self.assertEqual(self.provider.provider_id, 'rss-media')
        self.assertEqual(self.registry.select_saved(FEED, lambda _: True).provider_id, 'http')
        self.assertEqual(self.registry.select('rss+https://publisher.example/show').provider_id, 'rss-media')
        self.assertEqual(self.registry.select('https://publisher.example/show.xml').provider_id, 'http')
        self.assertEqual(self.provider.parse('rss+' + FEED)['id'], self.provider.parse(FEED)['id'])
        self.assertEqual(self.transport.requests, [])

    def check_reopened_selection(self, *, rotate):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            path = root / 'tasks.db'
            engine = Engine(path, self.registry)
            try:
                job = engine.create('rss+' + FEED, str(root))
                wait_for_job(engine, job, 'ready')
                self.assertEqual({url for url, _ in self.transport.requests}, {FEED})
                rows = engine.db.rows('SELECT id,path,source_id FROM files ORDER BY id')
                self.assertEqual([record['path'] for record in rows], ['One.mp3', 'Two.mp3'])
                engine.set_selection(job['id'], {'file_ids': [rows[0]['id']], 'selected': False})
                plan = engine.download_plan(job['id']).to_dict()
                self.assertEqual(plan['provider'], 'rss-media')
                self.assertNotIn('fixture=old', json.dumps(plan))
                self.transport.body = EPISODE
                with self.provider.open_file(rows[1]['source_id']) as original:
                    etag = original.headers['ETag']
                prefix = EPISODE[:5]
                (Path(job['destination']) / f'.gdd-{rows[1]["id"]}.part').write_bytes(prefix)
                engine.db.execute('UPDATE files SET bytes=?,prefix_hash=?,etag=?,size=? WHERE id=?',
                                  (len(prefix), hashlib.sha256(prefix).hexdigest(), etag, len(EPISODE), rows[1]['id']))
            finally:
                engine.close()
            if rotate:
                self.transport.url = MEDIA + 'new.mp3?fixture=new'
                self.transport.body = b'!' + EPISODE[1:]
            engine = Engine(path, self.registry)
            try:
                self.transport.declared_size = 123
                engine.refresh_index(job['id'])
                wait_for_job(engine, job, 'ready')
                self.assertEqual(engine.db.rows('SELECT size FROM files WHERE id=?', (rows[1]['id'],)),
                                 [{'size': len(EPISODE)}])
                engine.start()
                engine.action(job['id'], 'start')
                wait_for_job(engine, job, 'completed')
                destination = Path(job['destination'])
                self.assertEqual([record.name for record in destination.iterdir()], ['Two.mp3'])
                self.assertEqual((destination / 'Two.mp3').read_bytes(), self.transport.body)
                self.assertEqual(self.transport.requests[-1][0], self.transport.url)
                self.assertEqual(self.transport.requests[-1][1].get('Range'), None if rotate else 'bytes=5-')
                self.assertIsNotNone(engine.jobs()[0]['redownload_version'])
            finally:
                engine.close()

    def test_selected_episode_resumes_same_enclosure_after_reopen(self):
        self.check_reopened_selection(rotate=False)

    def test_rotated_enclosure_restarts_without_reusing_old_bytes(self):
        self.check_reopened_selection(rotate=True)

    def test_declared_length_is_an_estimate_and_refresh_keeps_the_completed_file(self):
        self.transport.declared_size = 10
        self.transport.body = EPISODE
        with TemporaryDirectory() as directory:
            engine = Engine(Path(directory) / 'tasks.db', self.registry)
            try:
                job = engine.create(FEED, directory)
                wait_for_job(engine, job, 'ready')
                first, selected = engine.db.rows('SELECT id,size FROM files ORDER BY id')
                self.assertEqual(selected['size'], 10)
                engine.set_selection(job['id'], {'file_ids': [first['id']], 'selected': False})
                engine.start()
                engine.action(job['id'], 'start')
                wait_for_job(engine, job, 'completed')
                self.assertEqual((Path(job['destination']) / 'Two.mp3').read_bytes(), EPISODE)
                engine.refresh_index(job['id'])
                wait_for_job(engine, job, 'ready')
                rows = engine.db.rows('SELECT id,size,state FROM files WHERE selected=1')
                self.assertEqual(rows, [{'id': selected['id'], 'size': len(EPISODE), 'state': 'completed'}])
            finally:
                engine.close()

    def test_invalid_xml_and_duplicate_episode_fail_without_binary_requests(self):
        for document in (b'<!DOCTYPE rss><rss version="2.0"><channel/></rss>',
                         feed(item('same', 'One', self.transport.url, 1), item('same', 'Two', self.transport.url, 1))):
            with self.subTest():
                self.transport.send_feed = response(document, headers={'Content-Type': 'application/rss+xml'})
                with self.assertRaises(AppError) as invalid:
                    self.provider.list_folder(self.provider.identity)
                self.assertEqual(invalid.exception.code, 'provider_rss_feed_invalid')
        self.assertEqual({url for url, _ in self.transport.requests}, {FEED})

    def test_defers_feed_rate_limit_and_rejects_non_media_episode_response(self):
        self.transport.send_feed = response(b'', status=429, headers={'Retry-After': '90'})
        with self.assertRaises(ProviderTemporaryError) as deferred:
            self.provider.list_folder(self.provider.identity)
        self.assertEqual(deferred.exception.retry_after, 90)
        self.transport.send_feed = None
        selected = self.provider.list_folder(self.provider.identity)['entries'][1]
        self.transport.media_mime = 'text/html'
        self.transport.body = b'error'
        with self.assertRaises(AppError) as refused:
            self.provider.open_file(selected['id'])
        self.assertEqual(refused.exception.code, 'provider_rss_episode_unavailable')
