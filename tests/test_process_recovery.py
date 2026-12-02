"""Real process-crash recovery against a loopback-only streamed transfer."""
import hashlib
import json
import signal
import sqlite3
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path

from tests.test_engine import PAYLOAD, TransferServer, entry, wait_for


CHILD = r'''
import json
import sys
import time
from pathlib import Path
from types import SimpleNamespace
from drive_downloader.engine import Engine
from tests.test_engine import FakeProvider, PAYLOAD, ROOT_ID, entry, wait_for

base, port, mode = Path(sys.argv[1]), int(sys.argv[2]), sys.argv[3]
provider = FakeProvider(SimpleNamespace(server_address=('127.0.0.1', port)),
                        [entry(body=PAYLOAD * 16)])
engine = Engine(base / 'state.sqlite', provider)
if mode == 'create':
    job = engine.create(ROOT_ID, str(base), concurrency=1, auto_start=True)
    (base / 'job.json').write_text(json.dumps(job))
    engine.start()
    while True:
        time.sleep(.1)
else:
    job = json.loads((base / 'job.json').read_text())
    assert engine.get(job['id'])['state'] == 'running'
    assert engine.db.rows('SELECT state FROM files')[0]['state'] == 'pending'
    engine.start()
    try:
        wait_for(lambda: engine.get(job['id'])['state'] in ('completed', 'failed'), timeout=15)
        assert engine.get(job['id'])['state'] == 'completed', engine.get(job['id'])
    finally:
        engine.close()
'''


class ProcessRecoveryTests(unittest.TestCase):
    def test_sigkill_during_transfer_restarts_without_manual_resume(self):
        server = TransferServer()
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        payload = PAYLOAD * 16
        ident = entry()['id']
        server.payloads[ident] = payload
        server.modes[ident] = 'slow'
        process = None
        try:
            with tempfile.TemporaryDirectory() as temporary:
                base = Path(temporary)
                command = [sys.executable, '-c', CHILD, str(base), str(server.server_address[1])]
                with (base / 'child.log').open('w+') as log:
                    process = subprocess.Popen(command + ['create'], stdout=log, stderr=log,
                                               cwd=Path(__file__).resolve().parents[1])

                    def durable_checkpoint():
                        self.assertIsNone(process.poll(), 'child exited before partial transfer')
                        parts = list(base.glob('Drive-*/.gdd-*.part'))
                        if not parts or not (base / 'state.sqlite').exists():
                            return None
                        try:
                            with sqlite3.connect(base / 'state.sqlite') as connection:
                                checkpoint, prefix_hash = connection.execute(
                                    'SELECT bytes,prefix_hash FROM files').fetchone()
                        except sqlite3.OperationalError:
                            return None
                        if checkpoint and prefix_hash and parts[0].stat().st_size >= checkpoint:
                            return parts[0], checkpoint, prefix_hash
                        return None

                    part, checkpoint, prefix_hash = wait_for(durable_checkpoint, timeout=10)
                    original_inode = part.stat().st_ino
                    with part.open('rb') as stream:
                        self.assertEqual(hashlib.sha256(stream.read(checkpoint)).hexdigest(), prefix_hash)
                    process.kill()
                    self.assertEqual(process.wait(timeout=5), -signal.SIGKILL)
                    partial_size = part.stat().st_size
                    self.assertGreaterEqual(partial_size, checkpoint)
                    self.assertGreater(checkpoint, 0)
                    self.assertLess(partial_size, len(payload))
                    self.assertFalse((part.parent / 'frame.exr').exists())
                    with sqlite3.connect(base / 'state.sqlite') as connection:
                        self.assertEqual(connection.execute('SELECT state FROM jobs').fetchone()[0], 'running')
                        self.assertEqual(connection.execute('SELECT state FROM files').fetchone()[0], 'downloading')

                    # A fresh interpreter recovers persisted intent via Engine.start().
                    # No resume action or synthetic database state is supplied.
                    server.modes[ident] = 'normal'
                    restarted = subprocess.run(command + ['restart'], stdout=log, stderr=log,
                                               cwd=Path(__file__).resolve().parents[1], timeout=20)
                    log.seek(0)
                    self.assertEqual(restarted.returncode, 0, log.read())
                job = json.loads((base / 'job.json').read_text())
                final = Path(job['destination']) / 'frame.exr'
                self.assertEqual(final.read_bytes(), payload)
                expected_hash = hashlib.sha256(payload).hexdigest()
                self.assertEqual(hashlib.sha256(final.read_bytes()).hexdigest(), expected_hash)
                self.assertEqual(final.stat().st_ino, original_inode)
                self.assertFalse(part.exists())
                self.assertGreaterEqual(len(server.requests_seen), 2)
                resumed = [headers.get('Range') for request_ident, headers in server.requests_seen
                           if request_ident == ident and headers.get('Range')]
                self.assertIn(f'bytes={checkpoint}-', resumed)
                with sqlite3.connect(base / 'state.sqlite') as connection:
                    self.assertEqual(connection.execute('SELECT state FROM jobs').fetchone()[0], 'completed')
                    self.assertEqual(connection.execute('SELECT state,bytes,local_hash FROM files').fetchone(),
                                     ('completed', len(payload), expected_hash))
        finally:
            if process is not None and process.poll() is None:
                process.kill()
                process.wait(timeout=5)
            server.shutdown()
            server.server_close()
            thread.join(timeout=3)


if __name__ == '__main__':
    unittest.main()
