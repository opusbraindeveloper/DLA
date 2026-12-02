import http.client
import json
import sqlite3
import subprocess
import sys
import threading
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from tests.legacy_storage import legacy_storage_source
from drive_downloader.engine import Engine
from drive_downloader.errors import AppError
from drive_downloader.media_catalog import MediaFormat, MediaItem, MediaSelection
from drive_downloader.media_dash_activation import (
    DASHVideoEvidence, DASHVideoExpected, VerifiedDASHVideo, _bounded_evidence)
from drive_downloader.media_merge import MergeBackend
from drive_downloader.media_service import MediaBackend, MediaService
from drive_downloader.media_drafts import MediaDraftStore
from drive_downloader.providers import ProviderRegistry
from drive_downloader.server import LocalServer
from drive_downloader.storage import Database


CAPABILITY = {
    'schema_version': 1,
    'state': 'verified',
    'candidate_id': 'fixture-candidate',
    'review_sha256': 'e' * 64,
    'scope': {
        'extractor': 'Generic', 'media_id': 'clip', 'format_id': 'v',
        'protocol': 'dash', 'video_codec': 'h264',
        'audio_codec': 'none', 'periods': 2,
    },
}


class TokenGate:
    def __init__(self):
        self.tokens = {}
        self.calls = []

    def add(self, token, fingerprint):
        self.tokens[token] = VerifiedDASHVideo(
            CAPABILITY, fingerprint, 'output.mp4')

    def validate(self, token, draft_id, revision, catalog, selection,
                 cancel_event=None):
        self.calls.append((token, draft_id, revision, cancel_event.is_set()))
        verified = self.tokens.pop(token, None)
        if verified is None:
            raise AppError('media_dash_activation_required')
        return verified

    def issue(self, draft_id, revision, catalog, selection, cancel_event=None):
        token = 'q' * 43
        self.add(token, 'a' * 64)
        return {'dash_video_only': CAPABILITY, 'activation_token': token}

    def close(self):
        self.tokens.clear()


class CapabilityGate:
    def __init__(self, entered=None, release=None):
        self.entered, self.release = entered, release
        self.cancel_states = []

    def issue(self, draft_id, revision, catalog, selection, cancel_event=None):
        self.cancel_states.append(cancel_event.is_set())
        if self.entered is not None:
            self.entered.set()
            self.release.wait(2)
        return {'dash_video_only': CAPABILITY, 'activation_token': 'x' * 43}

    def close(self):
        pass


def catalog_and_selection():
    catalog = MediaItem('Generic', 'clip', 'Clip', (
        MediaFormat('v', 'mp4', 'dash', video_codec='avc1.64001f',
                    audio_codec='none', drm=False),))
    selection = MediaSelection('Generic', 'clip', 'video', ('v',))
    return catalog, selection


class DASHActivationAtomicTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.backend = MediaBackend(Path('/trusted/backend.whl'))
        self.engine = Engine(self.root / 'tasks.db', ProviderRegistry(),
                             media_backend=self.backend)
        self.gate = TokenGate()
        self.engine.media.dash_video_gate = self.gate
        catalog, selection = catalog_and_selection()
        draft = self.engine.media_drafts.create('https://example.test/clip',
                                                catalog)
        self.draft = self.engine.media_drafts.select(
            draft['id'], selection, expected_revision=1)

    def tearDown(self):
        self.engine.close()
        self.temp.cleanup()

    def activate(self, token):
        return self.engine.activate_media(
            self.draft['id'], self.draft['revision'], str(self.root), token)

    def test_saved_dash_requires_fresh_gate_and_stale_replay_adds_no_job(self):
        first = 'a' * 64
        self.gate.add('first-token', first)
        job = self.activate('first-token')
        self.assertEqual(job['state'], 'ready')
        self.assertIs(job['activation_accepted'], True)
        self.assertEqual(self.engine.db.rows('PRAGMA user_version'),
                         [{'user_version': 9}])
        self.assertEqual(len(self.engine.db.rows(
            'SELECT * FROM media_dash_video_jobs')), 1)

        with self.assertRaises(AppError) as missing:
            self.activate(None)
        self.assertEqual(missing.exception.code,
                         'media_dash_activation_required')

        self.gate.add('fresh-token', first)
        replay = self.activate('fresh-token')
        self.assertEqual(replay['id'], job['id'])
        self.assertIs(replay['activation_accepted'], True)
        self.gate.add('stale-token', 'b' * 64)
        with self.assertRaises(AppError) as stale:
            self.activate('stale-token')
        self.assertEqual(stale.exception.code, 'media_dash_evidence_stale')
        self.assertEqual(len(self.engine.db.rows('SELECT * FROM jobs')), 1)
        self.assertEqual(len(self.engine.db.rows('SELECT * FROM files')), 1)

    def test_current_engine_reopens_schema9_but_dash_dispatch_stays_closed(self):
        self.gate.add('first-token', 'a' * 64)
        job = self.activate('first-token')
        self.engine.close()
        self.engine = Engine(self.root / 'tasks.db', ProviderRegistry(),
                             media_backend=self.backend)
        self.assertEqual(self.engine.get(job['id'])['state'], 'ready')
        plan = self.engine.download_plan(job['id']).to_dict()
        self.assertEqual(plan['items'][0]['transfer_mode'], 'dash-assembly')
        with self.assertRaises(AppError) as closed:
            self.engine.action(job['id'], 'start')
        self.assertEqual(closed.exception.code,
                         'media_dash_queue_unavailable')

    def test_previous_engine_rejects_activation_schema9_and_backup_is_usable(self):
        self.gate.add('first-token', 'a' * 64)
        self.activate('first-token')
        backup = next(self.root.glob('tasks.db.pre-media-v4-*.bak'))
        with sqlite3.connect(backup) as old_backup:
            self.assertEqual(old_backup.execute(
                'PRAGMA user_version').fetchone()[0], 4)
            self.assertEqual(old_backup.execute(
                'SELECT count(*) FROM jobs').fetchone()[0], 0)
        source = legacy_storage_source('f165d02')
        probe = self.root / 'old_storage.py'
        probe.write_text(source)
        self.engine.close()
        code = ("ns={'__package__':'drive_downloader'};"
                "exec(compile(open(%r).read(),'old','exec'),ns);"
                "ns['Database'](%r)" %
                (str(probe), str(self.root / 'tasks.db')))
        result = subprocess.run(
            [sys.executable, '-c', code], capture_output=True, text=True)
        self.engine = Engine(self.root / 'tasks.db', ProviderRegistry(),
                             media_backend=self.backend)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('Base de datos de una versión posterior', result.stderr)

    def test_cancel_during_backup_aborts_before_commit_and_ack(self):
        self.gate.add('first-token', 'a' * 64)
        native_backup = self.engine.db.backup

        def backup_then_cancel(target):
            native_backup(target)
            self.assertEqual(self.engine.media.cancel(),
                             {'cancellation_requested': True})

        with patch.object(self.engine.db, 'backup',
                          side_effect=backup_then_cancel):
            with self.assertRaises(AppError) as cancelled:
                self.activate('first-token')
        self.assertEqual(cancelled.exception.code, 'media_cancelled')
        self.assertEqual(self.engine.db.rows('PRAGMA user_version'),
                         [{'user_version': 4}])
        for table in ('jobs', 'media_jobs', 'media_dash_video_jobs',
                      'folders', 'files'):
            self.assertEqual(self.engine.db.rows('SELECT * FROM ' + table), [])
        self.assertEqual(list(self.root.glob('DLA-*')), [])

    def test_stop_during_backup_aborts_before_commit_and_ack(self):
        self.gate.add('first-token', 'a' * 64)
        native_backup = self.engine.db.backup

        def backup_then_stop(target):
            native_backup(target)
            self.engine.stop.set()

        with patch.object(self.engine.db, 'backup',
                          side_effect=backup_then_stop):
            with self.assertRaises(AppError) as stopped:
                self.activate('first-token')
        self.assertEqual(stopped.exception.code, 'media_stopped')
        self.assertEqual(self.engine.db.rows('PRAGMA user_version'),
                         [{'user_version': 4}])
        self.assertEqual(self.engine.db.rows('SELECT * FROM jobs'), [])
        self.assertEqual(self.engine.db.rows(
            'SELECT * FROM media_dash_video_jobs'), [])
        self.assertEqual(list(self.root.glob('DLA-*')), [])

    def test_cancel_after_replay_gate_prevents_ack_without_duplicate(self):
        self.gate.add('first-token', 'a' * 64)
        job = self.activate('first-token')
        self.gate.add('replay-token', 'a' * 64)
        native_validate = self.gate.validate

        def validate_then_cancel(*args, **kwargs):
            verified = native_validate(*args, **kwargs)
            self.assertEqual(self.engine.media.cancel(),
                             {'cancellation_requested': True})
            return verified

        with patch.object(self.gate, 'validate',
                          side_effect=validate_then_cancel):
            with self.assertRaises(AppError) as cancelled:
                self.activate('replay-token')
        self.assertEqual(cancelled.exception.code, 'media_cancelled')
        self.assertEqual(len(self.engine.db.rows('SELECT * FROM jobs')), 1)
        self.gate.add('retry-token', 'a' * 64)
        replay = self.activate('retry-token')
        self.assertEqual(replay['id'], job['id'])
        self.assertIs(replay['activation_accepted'], True)


class DASHCapabilityConcurrencyTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.db = Database(Path(self.temp.name) / 'tasks.db')
        self.store = MediaDraftStore(self.db)
        self.service = MediaService(
            self.store, threading.Event(),
            MediaBackend(Path('/trusted/backend.whl')))
        catalog, selection = catalog_and_selection()
        draft = self.store.create('https://example.test/clip', catalog)
        self.draft = self.store.select(
            draft['id'], selection, expected_revision=1)

    def tearDown(self):
        self.service.close()
        self.db.close()
        self.temp.cleanup()

    def capability(self):
        return self.service.dash_video_capability(
            self.draft['id'], self.draft['revision'])

    def test_cancelled_idle_state_is_cleared_for_real_retry(self):
        self.service.cancel()
        gate = CapabilityGate()
        self.service.dash_video_gate = gate
        self.assertEqual(self.capability()['dash_video_only'], CAPABILITY)
        self.assertEqual(gate.cancel_states, [False])

    def test_overlap_is_busy_and_cancel_is_visible_to_active_operation(self):
        entered, release = threading.Event(), threading.Event()
        gate = CapabilityGate(entered, release)
        self.service.dash_video_gate = gate
        result = []
        worker = threading.Thread(target=lambda: result.append(self.capability()))
        worker.start()
        self.assertTrue(entered.wait(1))
        with self.assertRaises(AppError) as busy:
            self.capability()
        self.assertEqual(busy.exception.code, 'media_busy')
        self.assertEqual(self.service.cancel(), {'cancellation_requested': True})
        release.set()
        worker.join(2)
        self.assertFalse(worker.is_alive())
        self.assertEqual(len(result), 1)


class DASHActivationAPITests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.engine = Engine(
            self.root / 'tasks.db', ProviderRegistry(),
            media_backend=MediaBackend(Path('/trusted/backend.whl')))
        self.engine.media.dash_video_gate = TokenGate()
        catalog, selection = catalog_and_selection()
        draft = self.engine.media_drafts.create(
            'https://example.test/clip', catalog)
        self.draft = self.engine.media_drafts.select(
            draft['id'], selection, expected_revision=1)
        self.server = LocalServer(0, self.engine, 'fixture-token', self.root)
        self.thread = threading.Thread(
            target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(2)
        self.engine.close()
        self.temp.cleanup()

    def request(self, action, body):
        connection = http.client.HTTPConnection(
            '127.0.0.1', self.server.server_port, timeout=3)
        connection.request(
            'POST', f'/api/media/drafts/{self.draft["id"]}/{action}',
            json.dumps(body),
            {'Host': self.server.expected_host,
             'X-App-Token': 'fixture-token',
             'Content-Type': 'application/json'})
        response = connection.getresponse()
        result = response.status, json.loads(response.read())
        connection.close()
        return result

    def test_exact_contract_omission_and_invalid_token_fail_closed(self):
        revision = self.draft['revision']
        status, issued = self.request(
            'dash-video-capability', {'expected_revision': revision})
        self.assertEqual(status, 200)
        self.assertEqual(set(issued), {'dash_video_only', 'activation_token'})
        self.assertEqual(issued['dash_video_only'], CAPABILITY)
        payload = {'expected_revision': revision,
                   'destination': str(self.root)}
        status, missing = self.request('activate', payload)
        self.assertEqual((status, missing['error_code']),
                         (400, 'media_dash_activation_required'))
        status, invalid = self.request(
            'activate', dict(payload, dash_activation_token='invalid'))
        self.assertEqual((status, invalid['error_code']),
                         (400, 'media_dash_activation_required'))
        status, job = self.request(
            'activate', dict(payload,
                             dash_activation_token=issued['activation_token']))
        self.assertEqual((status, job['state']), (200, 'ready'))
        self.assertIs(job['activation_accepted'], True)



class DASHEvidenceBoundsTests(unittest.TestCase):
    def test_evidence_limit_consumes_at_most_max_plus_one(self):
        expected = DASHVideoExpected(
            *(['a' * 64] * 6), ('a' * 64, 'a' * 64), 1, '1/1')
        evidence = DASHVideoEvidence(
            Path('/trusted/evidence'), 'manifest.mpd', 'output.mp4',
            'receipt.json', 'a' * 32, 'Generic', 'clip', 'v', 'dash',
            'fixture-candidate', expected,
            MergeBackend(Path('/trusted/ffmpeg'), Path('/trusted/ffprobe')))
        consumed = []

        def values():
            for index in range(1000):
                consumed.append(index)
                yield evidence

        with self.assertRaises(ValueError):
            _bounded_evidence(values())
        self.assertEqual(len(consumed), 33)


if __name__ == '__main__':
    unittest.main()
