import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

from drive_downloader.media_process import WorkerError, run_worker


@unittest.skipUnless(os.name == 'posix', 'POSIX supervision only')
class MediaProcessTests(unittest.TestCase):
    def setUp(self):
        self.processes = []
        spawn = subprocess.Popen

        def tracked_spawn(*args, **kwargs):
            process = spawn(*args, **kwargs)
            self.processes.append(process)
            return process

        self.spawn_patch = patch('drive_downloader.media_process.subprocess.Popen', tracked_spawn)
        self.spawn_patch.start()
        self.addCleanup(self.spawn_patch.stop)

    def tearDown(self):
        for process in self.processes:
            self.assertIsNotNone(process.returncode, 'direct worker was not reaped')
            self.assertFalse(self.is_running(process.pid), 'direct worker survived cleanup')

    def worker(self, script, payload=b'', **kwargs):
        return run_worker([sys.executable, '-I', '-c', script], payload, **kwargs)

    def assert_code(self, code, script, **kwargs):
        with self.assertRaises(WorkerError) as caught:
            self.worker(script, **kwargs)
        self.assertEqual(caught.exception.code, code)
        self.assertEqual(str(caught.exception), code)
        return caught.exception

    def test_exact_binary_round_trip_and_input_boundary(self):
        payload = bytes(range(256)) * 256
        self.assertEqual(self.worker('import sys; sys.stdout.buffer.write(sys.stdin.buffer.read())', payload), payload)
        self.assertEqual(self.worker('pass'), b'')

    def test_streaming_stdout_is_not_accumulated_and_keeps_output_budget(self):
        chunks=[]
        result=self.worker('import os; os.write(1,b"abc"*10000)',stdout_handler=chunks.append)
        self.assertEqual(result,b'')
        self.assertEqual(b''.join(chunks),b'abc'*10000)
        self.assert_code('output_limit','import os; os.write(1,b"x"*10000)',
                         stdout_handler=lambda chunk:None,max_output=100)

    def test_streaming_callback_failure_reaps_worker(self):
        def reject(chunk):raise ValueError('consumer failure')
        with self.assertRaisesRegex(ValueError,'consumer failure'):
            self.worker('import os,time; os.write(1,b"x"); time.sleep(30)',stdout_handler=reject)
        self.assert_code('invalid_argument','pass',stdout_handler=42)

    def test_concurrent_stdin_and_output_do_not_deadlock(self):
        result = self.worker('import sys; sys.stderr.buffer.write(b"x" * 131072); '
                             'sys.stderr.flush(); sys.stdout.buffer.write(sys.stdin.buffer.read())',
                             b'y' * 65536)
        self.assertEqual(result, b'y' * 65536)

    def test_stderr_flood_exceeds_budget(self):
        self.assert_code('output_limit', 'import os; exec("while True: os.write(2, b\'x\' * 65536)")',
                         max_output=8192, timeout=2)

    def test_stdout_flood_exceeds_budget(self):
        self.assert_code('output_limit', 'import os; exec("while True: os.write(1, b\'x\' * 65536)")',
                         max_output=8192, timeout=2)

    def test_combined_budget_counts_stderr(self):
        self.assert_code('output_limit', 'import os; os.write(1,b"12345"); os.write(2,b"67890")', max_output=9)
        self.assertEqual(self.worker('import os; os.write(1,b"12345"); os.write(2,b"67890")', max_output=10), b'12345')

    def test_timeout_includes_blocked_input(self):
        start = time.monotonic()
        self.assert_code('timeout', 'import time; time.sleep(30)', payload=b'x' * 65536, timeout=0.15)
        self.assertLess(time.monotonic() - start, 2)

    def test_cancellation(self):
        event = threading.Event()
        timer = threading.Timer(0.15, event.set)
        timer.start()
        try:
            self.assert_code('cancelled', 'import time; time.sleep(30)', cancel_event=event)
        finally:
            timer.join()
        self.assert_code('cancelled', 'raise RuntimeError("should never start")', cancel_event=event)

    def test_nonzero_exit_and_spawn_errors_are_sanitized(self):
        error = self.assert_code('worker_failed', 'import sys; sys.stderr.write("PRIVATE_DATA"); sys.exit(4)')
        self.assertNotIn('PRIVATE_DATA', repr(error))
        with self.assertRaises(WorkerError) as caught:
            run_worker(['/does-not-exist/PRIVATE_DATA'], b'PRIVATE_DATA')
        self.assertEqual(str(caught.exception), 'start_failed')
        self.assertIsNone(caught.exception.__cause__)

    def test_selector_creation_failure_never_spawns_child(self):
        with patch('drive_downloader.media_process.selectors.DefaultSelector',
                   side_effect=OSError('PRIVATE_DATA')):
            self.assert_code('io_failed', 'pass')
        self.assertEqual(self.processes, [])

    def test_default_environment_excludes_ambient_secrets(self):
        with patch.dict(os.environ, {'HTTP_PROXY': 'SECRET', 'COOKIE': 'SECRET', 'PYTHONPATH': '/SECRET'}):
            result = json.loads(self.worker('import os,json; print(json.dumps(dict(os.environ)))'))
        self.assertEqual(result, {'PATH': os.defpath, 'LANG': 'C.UTF-8'})
        result = json.loads(self.worker('import os,json; print(json.dumps(dict(os.environ)))',
                                       env={'LANG': 'C.UTF-8', 'TEST_VALUE': 'present'}))
        self.assertEqual(result, {'LANG': 'C.UTF-8', 'TEST_VALUE': 'present'})

    def test_descendant_holding_pipes_is_killed_after_parent_exits(self):
        self.check_descendant_cleanup(close_pipes=False)

    def test_descendant_closing_pipes_is_killed_even_on_success(self):
        self.check_descendant_cleanup(close_pipes=True)

    def check_descendant_cleanup(self, *, close_pipes):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'pid'
            script = ('import os,time; pid=os.fork(); '
                      f'open({str(path)!r},"w").write(str(pid)) if pid else None; '
                      'os._exit(0) if pid else None; ')
            if close_pipes:
                script += 'os.close(0); os.close(1); os.close(2); '
            script += 'time.sleep(30)'
            try:
                if close_pipes:
                    self.assertEqual(self.worker(script, timeout=1), b'')
                else:
                    self.assert_code('timeout', script, timeout=0.2)
                pid = int(path.read_text())
                deadline = time.monotonic() + 1
                while self.is_running(pid) and time.monotonic() < deadline:
                    time.sleep(0.01)
                self.assertFalse(self.is_running(pid), 'worker descendant survived cleanup')
            finally:
                if path.exists():
                    pid = int(path.read_text())
                    if self.is_running(pid):
                        os.kill(pid, signal.SIGKILL)

    @staticmethod
    def is_running(pid):
        # Orphan zombies are already dead; only their init-owned reaping remains.
        status = Path(f'/proc/{pid}/stat')
        try:
            return status.read_text().rsplit(')', 1)[1].split()[0] != 'Z'
        except (FileNotFoundError, ProcessLookupError):
            pass
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return False
        return True

    @unittest.skipUnless(sys.platform.startswith('linux'),'Linux parent-death guard')
    def test_direct_worker_dies_when_owning_process_is_killed(self):
        with tempfile.TemporaryDirectory() as directory:
            marker=Path(directory)/'worker-pid'
            code=f"import os,time; open({str(marker)!r},'w').write(str(os.getpid())); time.sleep(30)"
            parent_code=("from drive_downloader.media_process import run_worker; import sys; "
                         f"run_worker([sys.executable,'-I','-c',{code!r}],b'',timeout=35)")
            parent=subprocess.Popen([sys.executable,'-c',parent_code],start_new_session=True)
            worker=None
            try:
                deadline=time.monotonic()+5
                while not marker.exists() and time.monotonic()<deadline:
                    self.assertIsNone(parent.poll());time.sleep(.01)
                self.assertTrue(marker.exists())
                worker=int(marker.read_text())
                self.assertTrue(self.is_running(worker))
                parent.kill();self.assertEqual(parent.wait(timeout=5),-signal.SIGKILL)
                deadline=time.monotonic()+3
                while self.is_running(worker) and time.monotonic()<deadline:time.sleep(.01)
                self.assertFalse(self.is_running(worker),'direct worker survived parent SIGKILL')
            finally:
                if parent.poll() is None:parent.kill();parent.wait()
                if worker is not None and self.is_running(worker):os.kill(worker,signal.SIGKILL)

    @unittest.skipUnless(sys.platform.startswith('linux'),'Linux parent-death guard')
    def test_guard_rejects_stale_parent_before_executing_target(self):
        guard=Path(__file__).resolve().parents[1]/'drive_downloader/media_exec_guard.py'
        with tempfile.TemporaryDirectory() as directory:
            target=Path(directory)/'must-not-exist'
            result=subprocess.run([sys.executable,'-I','-S',str(guard),'1',sys.executable,'-c',
                f"open({str(target)!r},'w').write('ran')"],capture_output=True,timeout=5)
            self.assertEqual(result.returncode,125);self.assertFalse(target.exists())

    @unittest.skipUnless(sys.platform.startswith('linux'),'Linux resource limit guard')
    def test_memory_limit_reaches_exec_and_prevents_large_allocation(self):
        limit=128*1024*1024
        script="import resource,json; print(json.dumps(resource.getrlimit(resource.RLIMIT_AS)))"
        self.assertEqual(json.loads(self.worker(script,memory_limit_bytes=limit)),[limit,limit])
        script="try: bytearray(256*1024*1024)\nexcept MemoryError: print('bounded')\nelse: raise RuntimeError('allocation escaped limit')"
        self.assertEqual(self.worker(script,memory_limit_bytes=limit),b'bounded\n')
        environment=json.loads(self.worker('import os,json; print(json.dumps(dict(os.environ)))',memory_limit_bytes=limit))
        self.assertNotIn('_DLA_EXEC_MEMORY_LIMIT',environment)

    def test_invalid_or_unsupported_memory_limits_never_spawn(self):
        for value in (True,0,-1,1.5,2**63):
            with self.subTest(value=value):self.assert_code('invalid_argument','pass',memory_limit_bytes=value)
        with patch('drive_downloader.media_process.sys.platform','darwin'):
            self.assert_code('resource_limits_unsupported','pass',memory_limit_bytes=128*1024*1024)
        self.assertEqual(self.processes,[])

    def test_invalid_arguments_and_unsupported_platform(self):
        valid = [sys.executable, '-c', 'pass']
        for argv, payload, kwargs in [
                ('shell text', b'', {}), ([], b'', {}), ([1], b'', {}),
                (['python3', '-c', 'pass'], b'', {}), (['./worker'], b'', {}),
                (['x\0'], b'', {}), (valid, 'text', {}),
                *[(valid, b'', {'timeout': v}) for v in (True, 0, -1, 10 ** 1000, float('nan'), float('inf'), '1')],
                *[(valid, b'', {'max_output': v}) for v in (True, 0, -1, 1.5)],
                (valid, b'', {'env': {'KEY': 1}}), (valid, b'', {'env': {'BAD=KEY': 'x'}}),
                (valid, b'', {'env': {'KEY': '\0'}}), (valid, b'', {'cancel_event': object()})]:
            with self.subTest(argv=argv, kwargs=kwargs), self.assertRaises(WorkerError) as caught:
                run_worker(argv, payload, **kwargs)
            self.assertEqual(caught.exception.code, 'invalid_argument')
        with self.assertRaises(WorkerError) as caught:
            run_worker(valid, b'x' * 65537)
        self.assertEqual(caught.exception.code, 'input_limit')
        with patch('drive_downloader.media_process.os.name', 'nt'), self.assertRaises(WorkerError) as caught:
            run_worker(valid, b'')
        self.assertEqual(caught.exception.code, 'unsupported_platform')


class DescriptorPassingTests(unittest.TestCase):
    def test_only_explicit_descriptors_are_inherited(self):
        import fcntl
        import tempfile
        import json
        import sys
        import os
        with tempfile.TemporaryFile() as stream:
            stream.write(b'owned');stream.seek(0)
            allowed=fcntl.fcntl(stream.fileno(),fcntl.F_DUPFD_CLOEXEC,200)
            denied=fcntl.fcntl(stream.fileno(),fcntl.F_DUPFD_CLOEXEC,200)
            try:
                script = "import os,json; result={'data':os.read(%d,5).decode()};\ntry: os.fstat(%d); result['leaked']=True\nexcept OSError: result['leaked']=False\nprint(json.dumps(result))" % (allowed,denied)
                raw=run_worker([sys.executable,'-I','-c',script],b'',pass_fds=(allowed,))
                self.assertEqual(json.loads(raw),{'data':'owned','leaked':False})
            finally:
                os.close(allowed);os.close(denied)

    def test_invalid_descriptor_lists_fail_before_start(self):
        import sys
        for values in ((True,),(-1,),(0,),(3,3),([3],)):
            with self.subTest(values=values), self.assertRaises(WorkerError) as caught:
                run_worker([sys.executable,'-I','-c','pass'],b'',pass_fds=values)
            self.assertEqual(caught.exception.code,'invalid_argument')
