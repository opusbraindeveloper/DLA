"""Exercise the real scheduler, local DASH inventory and final assembler."""
from collections import defaultdict
from contextlib import contextmanager
import hashlib
import json
import multiprocessing
import os
from pathlib import Path
import signal
import sqlite3
import subprocess
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

from drive_downloader import v1_video_candidate as candidate
from drive_downloader.engine import Engine
from drive_downloader.errors import AppError
from drive_downloader.media_dash_activation import DASHVideoEvidence, DASHVideoExpected
from drive_downloader.media_dash_jobs import _LocalDASHResponse
from drive_downloader.media_merge import MergeBackend
from drive_downloader.media_service import MediaBackend
from drive_downloader.storage import publish_noreplace
from tests.test_media_dash_activation_real import FFMPEG, FFPROBE, _catalog, _fixture


@unittest.skipUnless(FFMPEG and FFPROBE, 'FFmpeg fixture')
class DASHVideoQueueTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        _fixture(self.root)
        receipt = candidate.run_local_video_candidate(
            self.root, 'manifest.mpd', 'output.mp4',
            ffmpeg=FFMPEG, ffprobe=FFPROBE, max_output_bytes=2 * 1024 * 1024)
        body = json.dumps(receipt, sort_keys=True, separators=(',', ':')).encode('ascii')
        (self.root / 'receipt.json').write_bytes(body)
        assembly = receipt['assembly']
        expected = DASHVideoExpected(
            hashlib.sha256(body).hexdigest(), receipt['manifest_sha256'],
            receipt['manifest_tree_sha256'], assembly['sha256'],
            assembly['packet_payloads_sha256'], assembly['packet_timing_sha256'],
            tuple(item['staged_sha256'] for item in receipt['period_bounds']),
            assembly['packets'], assembly['duration'])
        self.evidence = DASHVideoEvidence(
            self.root, 'manifest.mpd', 'output.mp4', 'receipt.json',
            receipt['retention']['run_id'], 'Generic', 'clip', 'v', 'dash',
            'local-dash-queue-fixture', expected, MergeBackend(Path(FFMPEG), Path(FFPROBE)))
        self.engine = self.open_engine()
        self.addCleanup(self.close_engine)
        item, selection = _catalog()
        draft = self.engine.media_drafts.create('https://example.test/clip', item)
        draft = self.engine.media_drafts.select(draft['id'], selection, expected_revision=1)
        token = self.engine.media.dash_video_capability(
            draft['id'], draft['revision'])['activation_token']
        job = self.engine.activate_media(draft['id'], draft['revision'], str(self.root), token)
        self.job_id = job['id']
        self.destination = Path(job['destination'])

    def open_engine(self, *, enabled=True):
        return _open_engine(self.evidence, enabled)

    def close_engine(self):
        if self.engine is not None:
            self.engine.close()
            self.engine = None

    def wait_for(self, condition):
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline:
            if condition():
                return
            time.sleep(.025)
        self.fail(str(self.engine.get(self.job_id)))

    def test_pause_reopen_resumes_prefix_and_reuses_completed_resource(self):
        self.check_interrupt_and_reopen('pause', 'paused', 'resume')
        self.assert_playback()

    def test_cancel_reopen_requires_explicit_retry(self):
        self.check_interrupt_and_reopen('cancel', 'cancelled', 'retry')

    def check_interrupt_and_reopen(self, action, state, resume):
        original = _LocalDASHResponse.iter_content
        entered, release = threading.Event(), threading.Event()
        attempts = defaultdict(list)

        def split(response, chunk_size):
            attempts[_source_name(response)].append(response.start)
            chunks = original(response, min(64, chunk_size))
            yield next(chunks)
            if len(attempts) == 2 and not entered.is_set():
                entered.set()
                if not release.wait(10):
                    raise TimeoutError('test did not release segment writer')
            yield from chunks

        with patch.object(_LocalDASHResponse, 'iter_content', split):
            self.engine.start()
            self.assertEqual(self.engine.get(self.job_id)['state'], 'ready')
            self.engine.action(self.job_id, 'start')
            try:
                self.assertTrue(entered.wait(15))
                self.engine.action(self.job_id, action)
            finally:
                release.set()
            self.wait_for(lambda: not self.engine.active)
            resources = self.engine.db.rows('SELECT * FROM media_segments ORDER BY ordinal')
            completed, partial = resources[:2]
            self.assertEqual(completed['state'], 'completed')
            self.assertEqual(partial['bytes'], 64)
            parent = self.destination / Path(partial['path']).parent
            inode = (parent / f'.gdd-{partial["id"]}.part').stat().st_ino
            self.engine.close()
            self.engine = self.open_engine()
            self.engine.start()
            self.assertEqual(self.engine.get(self.job_id)['state'], state)
            self.assertEqual((parent / f'.gdd-{partial["id"]}.part').stat().st_ino, inode)
            self.assertEqual(len(attempts), 2)
            first, second = attempts
            self.engine.action(self.job_id, resume)
            self.wait_for(lambda: self.engine.get(self.job_id)['state'] in ('completed', 'failed'))
            self.assertEqual(self.engine.get(self.job_id)['state'], 'completed',
                             self.engine.db.rows('SELECT error FROM files'))
        self.assertEqual(attempts[first], [0])
        self.assertEqual(attempts[second], [0, 64])
        self.assert_output()

    def test_sigkill_reuses_verified_prefix_and_discards_unconfirmed_tail(self):
        with self.crash_at(_crash_during_transfer):
            with sqlite3.connect(self.root / 'tasks.db') as database:
                rows = database.execute(
                    'SELECT id,path,bytes,state FROM media_segments ORDER BY ordinal LIMIT 2').fetchall()
            self.assertEqual(rows[0][-1], 'completed')
            resource_id, path, saved, _ = rows[1]
            self.assertEqual(saved, 128)
            part = self.destination / Path(path).parent / f'.gdd-{resource_id}.part'
            self.assertEqual(part.stat().st_size, 192)
            inode = part.stat().st_ino
        self.assertEqual(part.stat().st_ino, inode)
        original = _LocalDASHResponse.iter_content
        offsets = []

        def record(response, chunk_size):
            offsets.append(response.start)
            if len(offsets) == 1:
                self.assertEqual(part.stat().st_ino, inode)
                self.assertEqual(part.stat().st_size, 128)
            yield from original(response, chunk_size)

        self.engine = self.open_engine()
        self.assertEqual(self.engine.get(self.job_id)['state'], 'running')
        with patch.object(_LocalDASHResponse, 'iter_content', record):
            self.engine.start()
            self.wait_for(lambda: self.engine.get(self.job_id)['state'] in ('completed', 'failed'))
            self.assertEqual(self.engine.get(self.job_id)['state'], 'completed',
                             self.engine.db.rows('SELECT error FROM files'))
        self.assertEqual(offsets[0], 128)
        self.assertEqual(len(offsets), len(self.engine.db.rows('SELECT id FROM media_segments')) - 1)
        self.assert_output()

    def test_sigkill_after_final_rename_adopts_the_persisted_output(self):
        output = self.destination / 'Clip.mp4'
        with self.crash_at(_crash_after_publication):
            inode = output.stat().st_ino
            with sqlite3.connect(self.root / 'tasks.db') as database:
                row = database.execute('SELECT state,local_hash FROM files').fetchone()
            self.assertEqual(row, ('verifying', self.evidence.expected.output_sha256))
        self.engine = self.open_engine()
        with patch.object(_LocalDASHResponse, 'iter_content',
                          side_effect=AssertionError('published job fetched segment bytes')) as read:
            self.wait_for_completion()
            read.assert_not_called()
        self.assertEqual(output.stat().st_ino, inode)
        self.assert_output()

    def test_sigkill_before_segment_rename_reuses_full_checkpoint(self):
        with self.crash_at(_crash_before_segment_rename):
            with sqlite3.connect(self.root / 'tasks.db') as database:
                row = database.execute(
                    'SELECT bytes,size,state FROM media_segments ORDER BY ordinal LIMIT 1').fetchone()
            self.assertGreater(row[0], 0)
            self.assertEqual(row, (row[0], row[0], 'verifying'))
        original = _LocalDASHResponse.iter_content
        invoked = []

        def record(response, chunk_size):
            invoked.append(_source_name(response))
            yield from original(response, chunk_size)

        self.engine = self.open_engine()
        with patch.object(_LocalDASHResponse, 'iter_content', record):
            self.wait_for_completion()
        self.assertNotIn(('p0', 'init-stream0.m4s'), invoked)
        self.assertEqual(len(invoked), len(self.engine.db.rows('SELECT id FROM media_segments')) - 1)
        self.assert_output()

    @contextmanager
    def crash_at(self, target):
        self.close_engine()
        context = multiprocessing.get_context('spawn')
        entered = context.Event()
        process = context.Process(target=target, args=(self.evidence, self.job_id, entered))
        process.start()
        try:
            self.assertTrue(entered.wait(15))
            yield
        finally:
            if process.is_alive():
                process.kill()
            process.join(10)
        self.assertEqual(process.exitcode, -signal.SIGKILL)

    def wait_for_completion(self):
        self.engine.start()
        self.wait_for(lambda: self.engine.get(self.job_id)['state'] in ('completed', 'failed'))
        self.assertEqual(self.engine.get(self.job_id)['state'], 'completed',
                         self.engine.db.rows('SELECT error FROM files'))

    def assert_output(self):
        output = self.destination / 'Clip.mp4'
        self.assertEqual(hashlib.sha256(output.read_bytes()).hexdigest(),
                         self.evidence.expected.output_sha256)
        self.assertEqual([item.name for item in self.destination.iterdir()], ['Clip.mp4'])

    def assert_playback(self):
        output = str(self.destination / 'Clip.mp4')
        probe = subprocess.run(
            [FFPROBE, '-v', 'error', '-count_frames', '-show_entries',
             'format=duration:stream=codec_type,nb_read_frames', '-of', 'json', output],
            check=True, capture_output=True, timeout=20)
        report = json.loads(probe.stdout)
        self.assertEqual(report['streams'], [{'codec_type': 'video', 'nb_read_frames': '32'}])
        self.assertEqual(float(report['format']['duration']), 3.2)
        for position, color_channel in [('0.4', 2), ('1.7', 0), ('2.4', 0)]:
            decoded = subprocess.run(
                [FFMPEG, '-v', 'error', '-ss', position, '-i', output, '-frames:v', '1',
                 '-pix_fmt', 'rgb24', '-f', 'rawvideo', 'pipe:1'],
                check=True, capture_output=True, timeout=20)
            self.assertEqual(len(decoded.stdout), 64 * 48 * 3)
            pixel = decoded.stdout[:3]
            self.assertGreater(pixel[color_channel], 220)
            self.assertTrue(all(value < 30 for channel, value in enumerate(pixel)
                                if channel != color_channel))

    def test_stale_evidence_after_activation_stops_before_resource_write(self):
        with (self.root / 'manifest.mpd').open('ab') as manifest:
            manifest.write(b'\n')
        self.engine.start()
        self.engine.action(self.job_id, 'start')
        self.wait_for(lambda: self.engine.get(self.job_id)['state'] == 'failed')
        self.assertEqual(list(self.destination.iterdir()), [])
        row = self.engine.db.rows('SELECT error FROM files')[0]
        self.assertIn('evidencia DASH', row['error'])

    def test_existing_destination_is_preserved(self):
        output = self.destination / 'Clip.mp4'
        output.write_bytes(b'owned by the user')
        self.engine.start()
        self.engine.action(self.job_id, 'start')
        self.wait_for(lambda: self.engine.get(self.job_id)['state'] == 'failed')
        self.assertEqual(output.read_bytes(), b'owned by the user')
        self.assertEqual(list(self.destination.iterdir()), [output])

    def test_reopening_without_queue_opt_in_keeps_job_ready(self):
        self.engine.close()
        self.engine = self.open_engine(enabled=False)
        self.engine.start()
        with self.assertRaises(AppError) as unavailable:
            self.engine.action(self.job_id, 'start')
        self.assertEqual(unavailable.exception.code, 'media_dash_queue_unavailable')
        self.assertEqual(self.engine.get(self.job_id)['state'], 'ready')
        self.assertEqual(list(self.destination.iterdir()), [])


def _source_name(response):
    path = Path(os.readlink(f'/proc/self/fd/{response.fd}'))
    return path.parent.name, path.name


def _crash_during_transfer(evidence, job_id, entered):
    original = _LocalDASHResponse.iter_content
    seen = set()
    parked = threading.Event()

    def split(response, chunk_size):
        seen.add(_source_name(response))
        if len(seen) != 2:
            yield from original(response, chunk_size)
            return
        chunks = original(response, 64)
        yield next(chunks)
        time.sleep(1.1)
        yield next(chunks)
        yield next(chunks)
        entered.set()
        parked.wait(20)
        yield from chunks

    with patch.object(_LocalDASHResponse, 'iter_content', split):
        _run_until_killed(evidence, job_id)


def _crash_after_publication(evidence, job_id, entered):
    def publish(parent, part, final):
        result = publish_noreplace(parent, part, final)
        if final == 'Clip.mp4':
            entered.set()
            threading.Event().wait(20)
        return result

    with patch('drive_downloader.storage.publish_noreplace', publish):
        _run_until_killed(evidence, job_id)


def _crash_before_segment_rename(evidence, job_id, entered):
    def publish(parent, part, final):
        if final == 'resource-0':
            entered.set()
            threading.Event().wait(20)
        return publish_noreplace(parent, part, final)

    with patch('drive_downloader.storage.publish_noreplace', publish):
        _run_until_killed(evidence, job_id)


def _open_engine(evidence, enabled=True):
    return Engine(evidence.root / 'tasks.db',
                  media_backend=MediaBackend(Path('/trusted/backend.whl')),
                  dash_video_evidence=(evidence,), dash_video_queue=enabled)


def _run_until_killed(evidence, job_id):
    engine = _open_engine(evidence)
    try:
        engine.start()
        engine.action(job_id, 'start')
        threading.Event().wait(25)
    finally:
        engine.close()
