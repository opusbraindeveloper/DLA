"""A supervised reference contract, real HTTP bytes and the normal DASH queue."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import replace
import hashlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import tempfile
import threading
import time
import unittest
from unittest.mock import patch
from urllib.parse import urlsplit
import xml.etree.ElementTree as ET

from drive_downloader.engine import Engine
from drive_downloader.errors import AppError
from drive_downloader.http_transport import PinnedHTTPClient, validate_url
from drive_downloader.media_dash import parse_mpd
from drive_downloader.media_dash_binding import DASHOrigin
from drive_downloader.media_dash_fetch_worker import fetch_resource
from drive_downloader.media_dash_reference import DASHMediaReference
from drive_downloader.media_hls_assembly import local_resource_opener
from drive_downloader.media_merge import MergeBackend
from drive_downloader.media_service import MediaBackend
from drive_downloader.providers import ProviderRegistry
from drive_downloader.v1_video_candidate import run_local_video_candidate
from tests.test_media_dash_activation_real import FFMPEG, FFPROBE, TAG, _catalog, _fixture


@unittest.skipUnless(FFMPEG and FFPROBE, 'FFmpeg fixture')
class RemoteDASHQueueTests(unittest.TestCase):
    color_metadata = False

    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        _fixture(self.root, color_metadata=self.color_metadata)
        self.manifest = (self.root / 'manifest.mpd').read_bytes()
        self.resources = {item.relative_to(self.root).as_posix(): item.read_bytes()
                          for item in self.root.glob('p*/*.m4s')}
        self.lease = 'first'
        self.requests = []
        self.refuse = None
        owner = self

        class HTTPFixture(BaseHTTPRequestHandler):
            def do_GET(self):
                parsed = urlsplit(self.path)
                owner.requests.append(self.path)
                if parsed.path == '/manifest.mpd':
                    body = owner.body()
                else:
                    lease, _, name = parsed.path.lstrip('/').partition('/')
                    if lease != owner.lease or name == owner.refuse:
                        self.send_response(410)
                        self.end_headers()
                        return
                    body = owner.resources[name]
                self.send_response(200)
                self.send_header('Content-Length', str(len(body)))
                self.send_header('ETag', '"' + hashlib.sha256(body).hexdigest() + '"')
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *_):
                pass

        server = ThreadingHTTPServer(('127.0.0.1', 0), HTTPFixture)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        pinned = PinnedHTTPClient(allow_private=True, allowed_ports=(server.server_port,))
        self.url = 'https://dash.example.test/manifest.mpd'

        class FixtureClient:
            validate_url = staticmethod(validate_url)

            def open(self, url, headers=None):
                parsed = urlsplit(url)
                if parsed.netloc != 'dash.example.test':
                    raise AssertionError('unexpected fixture origin')
                path = parsed.path + ('?' + parsed.query if parsed.query else '')
                response = pinned.open(f'http://127.0.0.1:{server.server_port}' + path,
                                       headers=headers)
                response.url = url
                return response

        self.client = FixtureClient()
        self.engine = Engine(self.root / 'tasks.db', ProviderRegistry(http_client=self.client),
                             media_backend=MediaBackend(Path('/trusted/backend.whl')),
                             media_merge_backend=MergeBackend(Path(FFMPEG), Path(FFPROBE)),
                             dash_remote_video_queue=True)
        self.addCleanup(self.engine.close)
        self.catalog, self.selection = _catalog()
        self.catalog = replace(self.catalog, formats=(replace(self.catalog.formats[0], drm=None),))
        draft = self.engine.media_drafts.create('https://example.test/video', self.catalog)
        self.draft = self.engine.media_drafts.select(draft['id'], self.selection, expected_revision=1)
        for target, side_effect in [('drive_downloader.media_discovery.run_worker', self.supervised_reply),
                                    ('drive_downloader.media_dash_fetch.run_worker', self.fetch_reply)]:
            interception = patch(target, side_effect=side_effect)
            interception.start()
            self.addCleanup(interception.stop)

    def body(self):
        return self.manifest.replace(b'>p0/', f'>{self.lease}/p0/'.encode()).replace(
            b'>p1/', f'>{self.lease}/p1/'.encode())

    def supervised_reply(self, _, payload, **options):
        request = json.loads(payload)
        self.assertEqual(request['url'], 'https://example.test/video')
        self.assertEqual((request['delivery'], request['format_id']), ('dash', 'v'))
        manifest = parse_mpd(self.body(), self.url)
        origins = tuple(DASHOrigin(self.url, rep.key, rep.period_id, rep.adaptation_id,
                                  rep.representation_id, manifest.tree_sha256)
                        for rep in manifest.representations)
        reference = DASHMediaReference(self.catalog, self.selection, self.url, 'v', origins)
        return json.dumps({'ok': True, 'catalog': self.catalog.to_dict(),
                           'selection': self.selection.to_dict(), 'format_id': 'v',
                           'transfer_url': self.url, 'delivery': 'dash',
                           'dash_origins': reference.private_payload()}).encode()

    def fetch_reply(self, _, payload, **options):
        request = json.loads(payload)
        return json.dumps(fetch_resource(request['url'], offset=request.get('offset'),
                                         length=request.get('length'), client=self.client)).encode()

    def wait(self, condition):
        deadline = time.monotonic() + 15
        while time.monotonic() < deadline:
            if condition():
                return
            time.sleep(.025)
        self.fail(self.engine.db.rows('SELECT state,error,next_attempt FROM files'))

    def grant(self):
        return self.engine.media.dash_video_capability(self.draft['id'], self.draft['revision'])

    def activate(self, grant):
        return self.engine.activate_media(self.draft['id'], self.draft['revision'], str(self.root),
                                          grant['activation_token'])

    def test_remote_queue_renews_lease_and_assembles_the_http_segments(self):
        expected = run_local_video_candidate(self.root, 'manifest.mpd', 'expected.mp4',
                                             ffmpeg=FFMPEG, ffprobe=FFPROBE)
        started = self.activate(self.grant())
        self.assertEqual(started['state'], 'ready')
        self.assertEqual(self.requests, ['/manifest.mpd', '/manifest.mpd'])
        self.refuse = next(name for name in self.resources if 'p0/chunk' in name)
        self.engine.start()
        self.engine.action(started['id'], 'start')
        self.wait(lambda: bool(self.engine.db.rows('SELECT id FROM files WHERE next_attempt>?', (time.time(),))))
        completed = self.engine.db.rows("SELECT id,path FROM media_segments WHERE state='completed'")
        self.assertTrue(completed)
        self.assertIn('/first/' + self.refuse, self.requests)
        self.lease, self.refuse = 'renewed-PRIVATE', None
        # Advance the test's Retry-After checkpoint without waiting 30 seconds.
        self.engine.db.execute('DELETE FROM recovery WHERE key LIKE ?', ('provider_retry_at:media:%',))
        self.engine.db.execute('UPDATE files SET next_attempt=0 WHERE job_id=?', (started['id'],))
        self.engine.wake.set()
        self.wait(lambda: self.engine.get(started['id'])['state'] in ('completed', 'failed'))
        self.assertEqual(self.engine.get(started['id'])['state'], 'completed',
                         self.engine.db.rows('SELECT error FROM files'))
        output = Path(started['destination']) / 'Clip.mp4'
        self.assertEqual(hashlib.sha256(output.read_bytes()).hexdigest(), expected['assembly']['sha256'])
        self.assertTrue(any(path.startswith('/renewed-PRIVATE/') for path in self.requests))
        with self.engine.db.mutex:
            self.assertNotIn('renewed-PRIVATE', '\n'.join(self.engine.db.conn.iterdump()))

    def test_grant_rejects_timeline_change_before_creating_job(self):
        grant = self.grant()
        self.manifest = self.manifest.replace(b'PT3.2S', b'PT3.5S').replace(b'PT1.6S', b'PT1.7S')
        with self.assertRaisesRegex(AppError, 'evidencia DASH'):
            self.activate(grant)
        self.assertEqual(self.engine.db.rows('SELECT * FROM jobs'), [])

    def test_remote_admission_leaves_scheduler_free_and_respects_cancel(self):
        grant = self.grant()
        received, release = threading.Event(), threading.Event()

        def delayed_reply(*args, **options):
            received.set()
            if not release.wait(10):
                raise AssertionError('test did not release the resolver')
            return self.supervised_reply(*args, **options)

        with patch('drive_downloader.media_discovery.run_worker', side_effect=delayed_reply), ThreadPoolExecutor() as pool:
            future = pool.submit(self.activate, grant)
            try:
                self.assertTrue(received.wait(5))
                self.assertTrue(self.engine.guard.acquire(timeout=1))
                self.engine.guard.release()
                self.assertTrue(self.engine.media.cancel()['cancellation_requested'])
            finally:
                release.set()
            with self.assertRaises(AppError) as cancelled:
                future.result(timeout=5)
            self.assertEqual(cancelled.exception.code, 'media_cancelled')
        self.assertEqual(self.engine.db.rows('SELECT * FROM jobs'), [])

    def test_remote_transfer_budget_rejects_an_oversized_response_before_writing(self):
        with patch('drive_downloader.media_dash_jobs.MAX_DASH_REMOTE_TRANSFER_BYTES', 128):
            job = self.activate(self.grant())
            self.engine.start()
            self.engine.action(job['id'], 'start')
            self.wait(lambda: self.engine.get(job['id'])['state'] == 'failed')
        row = self.engine.db.rows('SELECT bytes,error FROM files')[0]
        self.assertEqual(row['bytes'], 0)
        self.assertIn('supera el límite', row['error'])
        self.assertTrue(all(item.stat().st_size == 0
                            for item in Path(job['destination']).rglob('*.part')))

    def use_nominal_timeline(self):
        manifest = ET.fromstring(self.manifest)
        for template in manifest.iter(TAG + 'SegmentTemplate'):
            template.remove(template.find(TAG + 'SegmentTimeline'))
            template.set('timescale', '10')
            template.set('duration', '9')
        self.manifest = ET.tostring(manifest)

    def test_nominal_last_fragment_uses_actual_packet_duration_with_bounded_descriptors(self):
        self.use_nominal_timeline()
        expected = run_local_video_candidate(self.root, 'manifest.mpd', 'expected.mp4',
                                             ffmpeg=FFMPEG, ffprobe=FFPROBE)
        active = maximum = 0

        def counted_opener(root, bindings):
            get_resource = local_resource_opener(root, bindings)

            @contextmanager
            def opened(resource):
                nonlocal active, maximum
                with get_resource(resource) as descriptor:
                    active += 1
                    maximum = max(maximum, active)
                    try:
                        yield descriptor
                    finally:
                        active -= 1
            return opened

        with patch('drive_downloader.media_dash_jobs.local_resource_opener', counted_opener):
            job = self.activate(self.grant())
            self.engine.start()
            self.engine.action(job['id'], 'start')
            self.wait(lambda: self.engine.get(job['id'])['state'] in ('completed', 'failed'))
        self.assertEqual(self.engine.get(job['id'])['state'], 'completed',
                         self.engine.db.rows('SELECT error FROM files'))
        output = Path(job['destination']) / 'Clip.mp4'
        self.assertEqual(hashlib.sha256(output.read_bytes()).hexdigest(), expected['assembly']['sha256'])
        self.assertEqual((active, maximum), (0, 2))

    def test_nominal_metadata_cannot_hide_packets_past_the_visible_end(self):
        self.use_nominal_timeline()
        self.manifest = self.manifest.replace(b'PT3.2S', b'PT3S').replace(b'PT1.6S', b'PT1.5S')
        job = self.activate(self.grant())
        self.engine.start()
        self.engine.action(job['id'], 'start')
        self.wait(lambda: self.engine.get(job['id'])['state'] in ('completed', 'failed'))
        self.assertEqual(self.engine.get(job['id'])['state'], 'failed')
        self.assertEqual(list(Path(job['destination']).glob('*.mp4')), [])


@unittest.skipUnless(FFMPEG and FFPROBE, 'FFmpeg fixture')
class RemoteDASHColourTests(unittest.TestCase):
    def test_remote_remux_preserves_explicit_nclx_description(self):
        fixture = RemoteDASHQueueTests()
        fixture.color_metadata = True
        self.addCleanup(fixture.doCleanups)
        fixture.setUp()
        first_init = next(data for name, data in fixture.resources.items() if '/init' in name)
        colour = b'colrnclx\x00\x01\x00\x01\x00\x01\x00'
        self.assertIn(colour, first_init)
        job = fixture.activate(fixture.grant())
        fixture.engine.start()
        fixture.engine.action(job['id'], 'start')
        fixture.wait(lambda: fixture.engine.get(job['id'])['state'] in ('completed', 'failed'))
        self.assertEqual(fixture.engine.get(job['id'])['state'], 'completed',
                         fixture.engine.db.rows('SELECT error FROM files'))
        output = Path(job['destination']) / 'Clip.mp4'
        self.assertIn(colour, output.read_bytes())
