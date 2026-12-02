"""Exercise actual scheduler claims and the transfer writer with owned in-memory origins."""
import collections
import hashlib
import os
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from drive_downloader.engine import Engine
from drive_downloader.errors import AppError
from drive_downloader.preferences import TRANSFER_LIMITS
from drive_downloader.providers import ProviderRegistry
from tests.test_google_drive_api import response
from tests.test_engine import wait_for


class SchedulerAdmissionTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.database = self.root / 'state.db'
        self.engine = Engine(self.database, ProviderRegistry())
        self.addCleanup(self.close)

    def close(self):
        self.engine.close()
        self.temp.cleanup()

    def job(self, source, count, *, concurrency=8):
        with patch.object(self.engine, '_queue_index'):
            job = self.engine.create(source, str(self.root), concurrency)
        with self.engine.db.transaction() as connection:
            connection.execute("UPDATE jobs SET state='running',index_complete=1 WHERE id=?", (job['id'],))
            connection.executemany(
                'INSERT INTO files(job_id,source_id,path,path_key,size) VALUES(?,?,?,?,1)',
                ((job['id'], (self.engine.provider.parse(source)['id'] if '://' in source else str(index)),
                  f'{index}.bin', f'{index}.bin') for index in range(count)))
        return self.engine.get(job['id'])

    def admit(self):
        with self.engine.guard, patch.object(self.engine.pool, 'submit') as submit:
            self.engine._admit_transfers()
        return [(call.args[1], call.args[2]) for call in submit.call_args_list
                if call.args[0] == self.engine._worker]

    @staticmethod
    def binary(*args, **kwargs):
        return response(b'a', headers={'Content-Length': '1', 'ETag': '"fixture-v1"'})

    def test_rounds_apply_global_provider_host_and_project_limits_under_sustained_load(self):
        drive_one = self.job('drive_fixture_one', 24, concurrency=1)
        drive_two = self.job('drive_fixture_two', 24)
        http_jobs = [
            self.job(f'{scheme}://{host}/{index}', 1)
            for index in range(20)
            for scheme, host in (('https', 'shared.example'), ('http', 'shared.example'),
                                 ('https', 'other.example'), ('https', 'third.example'))
        ]
        self.engine.save_preferences({'transfer_limits': {**TRANSFER_LIMITS, 'global': 5, 'http': 3,
                                                          'http_host': 2, 'google-drive': 2}})

        with (patch.object(self.engine.provider.drive, 'open_file', side_effect=self.binary),
              patch.object(self.engine.provider.http_client, 'open', side_effect=self.binary)):
            for _ in range(18):
                claims = self.admit()
                self.assertEqual(len(claims), 5)
                counts = collections.Counter(job['id'] for job, _ in claims)
                self.assertEqual(counts[drive_one['id']], 1)
                self.assertEqual(counts[drive_two['id']], 1)
                self.assertLessEqual(sum('://shared.example/' in job['source'] for job, _ in claims), 2)
                self.assertEqual(len(self.engine.active), 5)
                for job, item in claims:
                    self.engine._worker(job, item)
                self.assertEqual(self.engine.active, {})
                self.assertEqual(self.engine._active_scopes, {})

        counts = self.engine.db.rows("SELECT job_id,count(*) AS count FROM files WHERE state='completed' GROUP BY job_id")
        by_id = {row['job_id']: row['count'] for row in counts}
        self.assertEqual(sum(by_id.values()), 90)
        self.assertEqual(sum(job['id'] in by_id for job in http_jobs), 54)
        for job in (drive_one, drive_two, *http_jobs):
            if job['id'] not in by_id:
                continue
            sample = next(Path(job['destination']).glob('*.bin'))
            self.assertEqual(sample.read_bytes(), b'a')

    def test_retry_after_is_persistent_and_does_not_reduce_healthy_host_capacity(self):
        throttled = self.job('https://limited.example/tokenized?signature=private', 1)
        sibling = self.job('https://limited.example/other', 1)
        healthy = [self.job(f'https://healthy.example/{index}', 1) for index in range(3)]
        other = [self.job(f'https://another.example/{index}', 1) for index in range(3)]
        self.engine.save_preferences({'transfer_limits': {**TRANSFER_LIMITS, 'global': 6, 'http_host': 3}})
        with patch.object(self.engine.provider.http_client, 'open', return_value=response(
                b'', status=429, headers={'Retry-After': '240'})):
            active = next(pair for pair in self.admit() if pair[0]['id'] == throttled['id'])
            self.engine._worker(*active)
        deadline = self.engine._provider_wait_until(throttled)
        self.assertGreaterEqual(deadline, time.time() + 239)
        self.assertEqual(self.engine._provider_wait_until(sibling), deadline)
        self.assertEqual(self.engine._provider_wait_until(healthy[0]), 0)
        self.engine.close()
        self.engine = Engine(self.database)
        self.assertEqual(self.engine._provider_wait_until(throttled), deadline)
        claims = self.admit()
        self.assertCountEqual([job['id'] for job, _ in claims], [job['id'] for job in healthy + other])
        keys = [row['key'] for row in self.engine.db.rows('SELECT key FROM recovery')]
        self.assertTrue(keys)
        self.assertFalse(any('private' in key or 'limited.example' in key for key in keys))

    def test_lower_saved_limit_takes_effect_after_existing_workers_drain(self):
        job = self.job('drive_fixture_one', 8)
        self.engine.save_preferences({'transfer_limits': {**TRANSFER_LIMITS, 'global': 3}})
        saved = self.admit()
        self.assertEqual(len(saved), 3)
        with self.assertRaises(AppError):
            self.engine.save_preferences({'transfer_limits': {**TRANSFER_LIMITS, 'global': True}})
        self.assertEqual(self.engine.preferences()['transfer_limits']['global'], 3)
        self.engine.save_preferences({'transfer_limits': {**TRANSFER_LIMITS, 'global': 1}})
        with patch.object(self.engine.provider.drive, 'open_file', side_effect=self.binary):
            self.engine._worker(*saved[0])
            self.engine._worker(*saved[1])
            self.assertEqual(self.admit(), [])
            self.engine._worker(*saved[2])
        self.assertEqual(len(self.admit()), 1)
        self.assertEqual(self.engine.get(job['id'])['state'], 'running')

    def test_redirect_host_cooldown_requeues_the_file_not_the_original_host(self):
        affected = self.job('https://start.example/affected', 1)
        healthy = self.job('https://start.example/healthy', 1)
        wave = self.admit()
        selected = next(pair for pair in wave if pair[0]['id'] == affected['id'])
        response_429 = response(b'', status=429, headers={'Retry-After': '240'})
        response_429.redirect_host_retry_after = 240
        before = time.time()
        with patch.object(self.engine.provider.http_client, 'open', return_value=response_429):
            self.engine._worker(*selected)
        row = self.engine.db.rows('SELECT state,next_attempt FROM files WHERE job_id=?', (affected['id'],))[0]
        self.assertEqual(row['state'], 'pending')
        self.assertGreaterEqual(row['next_attempt'], before + 240)
        self.assertEqual(self.engine._provider_wait_until(healthy), 0)
        other = next(pair for pair in wave if pair[0]['id'] == healthy['id'])
        with patch.object(self.engine.provider.http_client, 'open', side_effect=self.binary):
            self.engine._worker(*other)
        self.assertEqual((Path(healthy['destination']) / '0.bin').read_bytes(), b'a')

    def test_live_scheduler_enforces_caps_while_workers_are_active(self):
        jobs = [self.job(f'https://shared.example/{index}', 1) for index in range(3)]
        jobs += [self.job(f'https://other.example/{index}', 1) for index in range(2)]
        jobs.append(self.job('drive_fixture_one', 1))
        self.engine.save_preferences({'transfer_limits': {**TRANSFER_LIMITS, 'global': 5,
                                                          'http': 4, 'http_host': 2}})
        barrier = threading.Condition()
        release = threading.Event()
        started = []

        def stopped(origin):
            with barrier:
                started.append(origin)
                barrier.notify_all()
            if not release.wait(10):
                raise AssertionError('Scheduler fixture did not release workers')
            return self.binary()

        with (patch.object(self.engine.provider.drive, 'open_file', side_effect=lambda *_a, **_k: stopped('drive')),
              patch.object(self.engine.provider.http_client, 'open',
                           side_effect=lambda url, **_k: stopped(url.split('/')[2]))):
            try:
                self.engine.start()
                with barrier:
                    self.assertTrue(barrier.wait_for(lambda: len(started) >= 5, 5))
                    self.assertCountEqual(started, ['drive', 'shared.example', 'shared.example',
                                                    'other.example', 'other.example'])
                with self.engine.guard:
                    self.assertEqual(len(self.engine.active), 5)
                    self.assertEqual(collections.Counter(self.engine._active_scopes.values()),
                                     {('google-drive', None): 1, ('http', 'shared.example'): 2,
                                      ('http', 'other.example'): 2})
            finally:
                release.set()
            deadline = time.monotonic() + 6
            while time.monotonic() < deadline:
                if all(self.engine.get(job['id'])['state'] == 'completed' for job in jobs):
                    break
                time.sleep(.025)
            self.assertTrue(all(self.engine.get(job['id'])['state'] == 'completed' for job in jobs))
        for job in jobs:
            self.assertEqual((Path(job['destination']) / '0.bin').read_bytes(), b'a')

    def test_pause_releases_the_transfer_slot_while_dns_is_stalled(self):
        job = self.job('https://slow.example/item', 1)
        entered, release = threading.Event(), threading.Event()

        def stalled(*_args, **_kwargs):
            entered.set()
            if not release.wait(5):
                raise AssertionError('DNS fixture was not released')
            return []

        with (patch.object(self.engine.provider.http_client, '_resolver', side_effect=stalled),
              patch('drive_downloader.http_transport._PinnedConnection') as connection):
            try:
                self.engine.start()
                self.assertTrue(entered.wait(2))
                self.engine.action(job['id'], 'pause')
                wait_for(lambda: not self.engine.active, timeout=1)
                item, = self.engine.files(job['id'])['items']
                self.assertEqual((item['state'], item['bytes']), ('pending', 0))
                self.assertEqual(self.engine.get(job['id'])['state'], 'paused')
                self.assertFalse(release.is_set())
                connection.assert_not_called()
            finally:
                release.set()

    def test_slow_recovery_sync_allows_another_project_to_start_and_finish(self):
        slow = self.job('https://slow.example/old', 1)
        healthy = self.job('https://healthy.example/new', 1)
        self.engine.db.execute("UPDATE jobs SET state='ready' WHERE id=?", (healthy['id'],))
        previous = Path(slow['destination']) / '0.bin'
        previous.write_bytes(b'a')
        self.engine.db.execute("UPDATE files SET local_hash=? WHERE job_id=?",
                               (hashlib.sha256(b'a').hexdigest(), slow['id']))
        parent = previous.parent.stat()
        reached = threading.Event()
        release = threading.Event()
        sync = os.fsync

        def slow_sync(fd):
            info = os.fstat(fd)
            if (info.st_dev, info.st_ino) == (parent.st_dev, parent.st_ino):
                reached.set()
                if not release.wait(10):
                    raise AssertionError('The fixture did not release the destination')
            sync(fd)

        starter = threading.Thread(target=self.engine.action, args=(healthy['id'], 'start'))
        with (patch.object(self.engine.provider.http_client, 'open', side_effect=self.binary) as network,
              patch('drive_downloader.engine.os.fsync', side_effect=slow_sync)):
            try:
                self.engine.start()
                self.assertTrue(reached.wait(4))
                starter.start()
                wait_for(lambda: self.engine.get(healthy['id'])['state'] == 'completed', timeout=2)
                item, = self.engine.files(slow['id'])['items']
                self.assertEqual(item['state'], 'downloading')
                self.engine.action(slow['id'], 'pause')
            finally:
                release.set()
                if starter.ident is not None:
                    starter.join(4)
            wait_for(lambda: not self.engine.active)
            self.assertEqual(self.engine.get(slow['id'])['state'], 'paused')
            item, = self.engine.files(slow['id'])['items']
            self.assertEqual(item['state'], 'pending')
            self.engine.action(slow['id'], 'resume')
            wait_for(lambda: self.engine.get(slow['id'])['state'] == 'completed')
        self.assertEqual([call.args[0] for call in network.call_args_list],
                         ['https://healthy.example/new'])
        self.assertEqual(previous.read_bytes(), b'a')
        self.assertEqual((Path(healthy['destination']) / '0.bin').read_bytes(), b'a')


if __name__ == '__main__':
    unittest.main()
