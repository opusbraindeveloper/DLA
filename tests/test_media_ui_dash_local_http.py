import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import unittest

from drive_downloader import v1_video_candidate as candidate
from drive_downloader.engine import Engine
from drive_downloader.media_dash_activation import DASHVideoEvidence, DASHVideoExpected
from drive_downloader.media_merge import MergeBackend
from drive_downloader.media_service import MediaBackend
from drive_downloader.providers import ProviderRegistry
from drive_downloader.server import LocalServer
from tests.test_media_dash_activation_real import FFMPEG, FFPROBE, _catalog, _fixture


@unittest.skipUnless(FFMPEG and FFPROBE, 'FFmpeg fixture')
class MediaUIDASHLocalHTTPTests(unittest.TestCase):
    def test_real_handlers_loopback_gate_positive_and_stale(self):
        self._exercise('test_media_ui_dash_local_http.mjs')

    @unittest.skipUnless(os.environ.get('PLAYWRIGHT_MODULE'), 'Set PLAYWRIGHT_MODULE for Chromium acceptance')
    def test_chromium_loopback_gate_positive_and_stale(self):
        self._exercise('dash_browser.mjs', queue=True)

    def _exercise(self, script, *, queue=False):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            _fixture(root)
            receipt = candidate.run_local_video_candidate(
                root, 'manifest.mpd', 'output.mp4',
                ffmpeg=FFMPEG, ffprobe=FFPROBE,
                max_output_bytes=2 * 1024 * 1024, timeout=60)
            receipt_body = json.dumps(
                receipt, sort_keys=True, separators=(',', ':')).encode('ascii')
            (root / 'receipt.json').write_bytes(receipt_body)
            assembly = receipt['assembly']
            expected = DASHVideoExpected(
                hashlib.sha256(receipt_body).hexdigest(),
                receipt['manifest_sha256'], receipt['manifest_tree_sha256'],
                assembly['sha256'], assembly['packet_payloads_sha256'],
                assembly['packet_timing_sha256'],
                tuple(item['staged_sha256'] for item in receipt['period_bounds']),
                assembly['packets'], assembly['duration'])
            evidence = DASHVideoEvidence(
                root, 'manifest.mpd', 'output.mp4', 'receipt.json',
                receipt['retention']['run_id'], 'Generic', 'clip', 'v',
                'dash', 'v1-local-ui-http', expected,
                MergeBackend(Path(FFMPEG), Path(FFPROBE)))
            engine = Engine(
                root / 'tasks.db', ProviderRegistry(),
                media_backend=MediaBackend(Path('/trusted/backend.whl')),
                dash_video_evidence=(evidence,), dash_video_queue=queue)
            server = LocalServer(0, engine, 'j5-local-fixture-token')
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                if queue:
                    engine.start()
                item, selection = _catalog()
                draft = engine.media_drafts.create(
                    'https://example.test/clip', item)
                draft = engine.media_drafts.select(
                    draft['id'], selection, expected_revision=1)
                environment = dict(os.environ,
                    DLA_UI_BASE=server.expected_origin,
                    DLA_UI_TOKEN='j5-local-fixture-token',
                    DLA_UI_DRAFT=draft['id'],
                    DLA_UI_DESTINATION=str(root),
                    DLA_UI_OUTPUT=str(root / 'output.mp4'),
                    DLA_UI_SUCCESS=str(
                        root / receipt['retention']['relative_path'] /
                        'success.json'))
                result = subprocess.run(
                    ['node', '--test', 'tests/' + script],
                    cwd=Path(__file__).parents[1], env=environment,
                    capture_output=True, text=True, timeout=120)
                sys.stdout.write(result.stdout)
                sys.stderr.write(result.stderr)
                self.assertEqual(result.returncode, 0)
                jobs = engine.db.rows('SELECT * FROM jobs')
                self.assertEqual(len(jobs), 1)
                self.assertEqual(len(engine.db.rows(
                    'SELECT * FROM media_dash_video_jobs')), 1)
                if queue:
                    self.assertEqual(jobs[0]['state'], 'completed')
                    output = Path(jobs[0]['destination']) / 'Clip.mp4'
                    self.assertEqual(hashlib.sha256(output.read_bytes()).hexdigest(),
                                     expected.output_sha256)
            finally:
                server.shutdown()
                server.server_close()
                thread.join(3)
                engine.close()


if __name__ == '__main__':
    unittest.main()
