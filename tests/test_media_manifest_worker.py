import base64
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import runpy
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

from drive_downloader.media_hls import HLSPlanError, load_hls_plan
from drive_downloader.media_process import WorkerError, run_worker

BODY=b'#EXTM3U\n#EXT-X-TARGETDURATION:4\n#EXTINF:4,\na.ts\n#EXT-X-ENDLIST\n'


class ManifestBoundaryTests(unittest.TestCase):
    def test_private_dns_rejected_by_real_child(self):
        with self.assertRaisesRegex(HLSPlanError,'media_network_policy_rejected'):
            load_hls_plan('http://127.0.0.1/manifest',timeout=5)

    def test_exact_output_contract_and_secrets_only_in_pipe(self):
        response=json.dumps({'ok':True,'url':'https://cdn.example/after/list.m3u8',
                            'body':base64.b64encode(BODY).decode()}).encode()
        with patch('drive_downloader.media_process.run_worker',return_value=response) as run:
            plan=load_hls_plan('https://page.example/?SECRET')
        self.assertEqual(plan.segments[0].resource.url,'https://cdn.example/after/a.ts')
        self.assertNotIn('SECRET',repr(run.call_args.args[0]))
        self.assertIn(b'SECRET',run.call_args.args[1])

    def test_invalid_worker_output_is_sanitized(self):
        responses=[b'PRIVATE',b'[]',b'{"ok":false,"code":"PRIVATE"}',
                   b'{"ok":true,"url":"https://example.org/","body":"PRIVATE!"}',
                   b'{"ok":true,"url":"https://example.org/","body":null}']
        for response in responses:
            with self.subTest(response=response),patch('drive_downloader.media_process.run_worker',return_value=response):
                with self.assertRaisesRegex(HLSPlanError,'hls_worker_response_invalid'):
                    load_hls_plan('https://example.org/')

    def test_precancelled_request_does_not_spawn(self):
        cancel=threading.Event();cancel.set()
        with patch('subprocess.Popen') as spawn,self.assertRaises(WorkerError) as caught:
            load_hls_plan('https://example.org/',cancel_event=cancel)
        self.assertEqual(caught.exception.code,'cancelled');spawn.assert_not_called()

    def test_frozen_dispatch_precedes_desktop_and_rejects_interpreter_override(self):
        launcher=Path(__file__).resolve().parents[1]/'packaging/native-linux/launcher.py'
        with patch.object(sys,'argv',['dla','--media-manifest-worker']),patch('drive_downloader.media_manifest_worker.main',return_value=0) as worker,patch('drive_downloader.__main__.main') as desktop:
            with self.assertRaises(SystemExit):runpy.run_path(str(launcher),run_name='__main__')
            worker.assert_called_once_with();desktop.assert_not_called()
        with patch.object(sys,'frozen',True,create=True),self.assertRaisesRegex(HLSPlanError,'hls_frozen_worker_unavailable'):
            load_hls_plan('https://example.org/',interpreter='/untrusted')

    def test_retryable_http_status_is_preserved_as_sanitized_code(self):
        from unittest.mock import Mock
        from drive_downloader.media_manifest_worker import fetch_manifest
        for status in (429,500,502,503,504):
            transport=Mock(open=Mock(return_value=Mock(status=status,headers={})))
            self.assertEqual(fetch_manifest('https://example.org/',transport),{'ok':False,'code':'hls_manifest_retry','retry_after':30})
            response=json.dumps({'ok':False,'code':'hls_manifest_retry','retry_after':30}).encode()
            with patch('drive_downloader.media_process.run_worker',return_value=response):
                with self.assertRaisesRegex(HLSPlanError,'hls_manifest_retry'):
                    load_hls_plan('https://example.org/')

    def test_extractor_http_contract_is_exact_and_validated(self):
        from drive_downloader.media_discovery import discover,MediaDiscoveryHTTPError,MediaDiscoveryError
        message={'ok':False,'code':'media_http_failure','status':503,'retry_after':120}
        with patch('drive_downloader.media_discovery.run_worker',return_value=json.dumps(message).encode()):
            with self.assertRaises(MediaDiscoveryHTTPError) as caught:discover('https://example.org/',backend_wheel='/trusted/wheel')
        self.assertEqual((caught.exception.status,caught.exception.retry_after),(503,120))
        for changes in ({'status':True},{'status':404},{'retry_after':True},{'retry_after':-1},{'retry_after':float('inf')},{'secret':'PRIVATE'}):
            response=json.dumps(dict(message,**changes)).encode()
            with patch('drive_downloader.media_discovery.run_worker',return_value=response):
                with self.assertRaises(MediaDiscoveryError) as caught:discover('https://example.org/',backend_wheel='/trusted/wheel')
            self.assertEqual(caught.exception.code,'media_worker_response_invalid')

    def test_refused_manifest_preserves_bounded_refresh_signal(self):
        from unittest.mock import Mock
        from drive_downloader.media_manifest_worker import fetch_manifest
        from drive_downloader.media_hls import HLSReferenceExpired
        for status in (403,410):
            message=fetch_manifest('https://example.org/?SECRET',Mock(open=Mock(return_value=Mock(status=status,headers={'Retry-After':'120'}))))
            self.assertEqual(message,{'ok':False,'code':'hls_manifest_reference_refused','retry_after':120})
            with patch('drive_downloader.media_process.run_worker',return_value=json.dumps(message).encode()):
                with self.assertRaises(HLSReferenceExpired) as caught:load_hls_plan('https://example.org/')
            self.assertEqual(caught.exception.retry_after,120)
        for delay in (True,None,'SECRET',-1,float('inf'),float('nan'),2**31):
            message={'ok':False,'code':'hls_manifest_reference_refused','retry_after':delay}
            with patch('drive_downloader.media_process.run_worker',return_value=json.dumps(message).encode()):
                with self.assertRaisesRegex(HLSPlanError,'hls_worker_response_invalid'):load_hls_plan('https://example.org/')

    def test_retry_after_seconds_date_and_invalid_values(self):
        from drive_downloader.media_manifest_worker import retry_delay
        from drive_downloader.media_hls import MAX_RETRY_SECONDS
        self.assertEqual(retry_delay({'retry-after':'120'}),120)
        self.assertEqual(retry_delay({'Retry-After':' 0 '}),0)
        self.assertEqual(retry_delay({'Retry-After':'9'*100}),MAX_RETRY_SECONDS)
        with patch('drive_downloader.media_manifest_worker.time.time',return_value=0):
            self.assertEqual(retry_delay({'Retry-After':'Thu, 01 Jan 1970 00:02:00 GMT'}),120)
        for value in ('-1','NaN','Infinity','SECRET','1.5',None):
            with self.subTest(value=value):self.assertEqual(retry_delay({'Retry-After':value}),30)

    def test_retry_after_survives_metadata_transport_and_worker_boundary(self):
        from unittest.mock import Mock
        from tests.test_media_transport import Response
        from drive_downloader.media_transport import MediaMetadataTransport
        from drive_downloader.media_manifest_worker import fetch_manifest
        from drive_downloader.media_hls import HLSRetryError
        response=Response(status=503,headers={'retry-after':'120','Set-Cookie':'SECRET'})
        transport=MediaMetadataTransport(Mock(open=Mock(return_value=response)))
        message=fetch_manifest('https://example.org/',transport)
        self.assertEqual(message,{'ok':False,'code':'hls_manifest_retry','retry_after':120})
        self.assertNotIn('SECRET',json.dumps(message))
        with patch('drive_downloader.media_process.run_worker',return_value=json.dumps(message).encode()):
            with self.assertRaises(HLSRetryError) as caught:load_hls_plan('https://example.org/')
        self.assertEqual(caught.exception.retry_after,120)
        self.assertEqual(str(caught.exception),'hls_manifest_retry')

    def test_worker_retry_delay_rejects_nonfinite_negative_and_extra_fields(self):
        for delay in (True,None,'SECRET',-1,float('inf'),float('nan'),2**31):
            response=json.dumps({'ok':False,'code':'hls_manifest_retry','retry_after':delay}).encode()
            with self.subTest(delay=delay),patch('drive_downloader.media_process.run_worker',return_value=response):
                with self.assertRaisesRegex(HLSPlanError,'hls_worker_response_invalid'):
                    load_hls_plan('https://example.org/')
        response=b'{"ok":false,"code":"hls_manifest_fetch_failed","retry_after":120}'
        with patch('drive_downloader.media_process.run_worker',return_value=response):
            with self.assertRaisesRegex(HLSPlanError,'hls_worker_response_invalid'):load_hls_plan('https://example.org/')

    def test_legacy_retry_error_without_delay_remains_accepted(self):
        response=b'{"ok":false,"code":"hls_manifest_retry"}'
        with patch('drive_downloader.media_process.run_worker',return_value=response):
            with self.assertRaisesRegex(HLSPlanError,'hls_manifest_retry'):load_hls_plan('https://example.org/')


class ManifestDeadlineTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory();self.addCleanup(self.temp.cleanup)
        self.root=Path(self.temp.name);self.started=threading.Event();self.release=threading.Event()
        self.mode='normal';owner=self
        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                owner.started.set()
                if owner.mode=='headers':owner.release.wait(5)
                try:
                    self.send_response(200);self.send_header('Content-Length',str(len(BODY)));self.end_headers()
                    if owner.mode=='body':
                        self.wfile.write(BODY[:1]);self.wfile.flush();owner.release.wait(5)
                        self.wfile.write(BODY[1:])
                    else:self.wfile.write(BODY)
                except (BrokenPipeError,ConnectionResetError):pass
            def log_message(self,*args):pass
        self.server=ThreadingHTTPServer(('127.0.0.1',0),Handler)
        self.thread=threading.Thread(target=self.server.serve_forever,daemon=True);self.thread.start()
        source=Path(__file__).resolve().parents[1]
        script=self.root/'fixture.py'
        script.write_text("""import sys,json,os
from pathlib import Path
from dataclasses import replace
sys.path.insert(0,sys.argv[1])
from drive_downloader.media_manifest_worker import fetch_manifest
from drive_downloader.media_transport import MediaMetadataTransport
from drive_downloader.http_transport import PinnedHTTPClient
Path(sys.argv[3]).write_text(str(os.getpid()))
port=int(sys.argv[2])
metadata=MediaMetadataTransport(PinnedHTTPClient(allow_private=True,allowed_ports=(port,)))
class Fixture:
 def open(self,url):
  response=metadata.open('http://127.0.0.1:'+str(port)+'/manifest')
  return replace(response,url=url)
request=json.loads(sys.stdin.buffer.read())
print(json.dumps(fetch_manifest(request['url'],Fixture())))
""")
        self.command=[sys.executable,'-I',str(script),str(source),str(self.server.server_port),str(self.root/'pid')]
        self.mock=patch('drive_downloader.media_process.run_worker',side_effect=lambda argv,payload,**kw:run_worker(self.command,payload,**kw))
        self.mock.start();self.addCleanup(self.mock.stop)

    def tearDown(self):
        self.release.set();self.server.shutdown();self.server.server_close();self.thread.join(3)

    def assert_child_reaped(self):
        pid=int((self.root/'pid').read_text())
        with self.assertRaises(ProcessLookupError):os.kill(pid,0)

    def test_real_http_completion(self):
        plan=load_hls_plan('https://example.org/list.m3u8',timeout=5)
        self.assertEqual(len(plan.segments),1);self.assert_child_reaped()

    def test_whole_deadline_kills_stalled_headers_and_body(self):
        for mode in ('headers','body'):
            with self.subTest(mode=mode):
                self.mode=mode;start=time.monotonic()
                with self.assertRaises(WorkerError) as caught:
                    load_hls_plan('https://example.org/',timeout=.5)
                self.assertEqual(caught.exception.code,'timeout')
                self.assertLess(time.monotonic()-start,2)
                self.assert_child_reaped()

    def test_cancel_during_http_read_reaps_child(self):
        self.mode='body';cancel=threading.Event()
        def trigger():
            if self.started.wait(3):cancel.set()
        thread=threading.Thread(target=trigger);thread.start()
        try:
            with self.assertRaises(WorkerError) as caught:
                load_hls_plan('https://example.org/',timeout=5,cancel_event=cancel)
            self.assertEqual(caught.exception.code,'cancelled');self.assert_child_reaped()
        finally:thread.join(4)
