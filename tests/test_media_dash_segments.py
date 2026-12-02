from dataclasses import replace
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import threading
import unittest
from unittest.mock import Mock

from drive_downloader.http_transport import PinnedHTTPClient
from drive_downloader.media_dash import DASHPlanError, DASHResource
from drive_downloader.media_dash_fetch import DASHIndexIdentity
from drive_downloader.media_dash_segments import indexed_segment_provider, DASHSourceChanged
from tests.test_media_segments import Response

URL='https://cdn.example/a?PRIVATE'

class DASHIndexedSegmentTests(unittest.TestCase):
    def setUp(self):
        self.identity=DASHIndexIdentity(DASHResource(URL,0,5),URL,30,'"v1"','a'*64)
        self.resource=DASHResource(URL,10,5)

    def provider(self, response, identity=None, resource=None):
        response.url=URL
        self.client=Mock(open=Mock(return_value=response))
        return indexed_segment_provider('segment',resource or self.resource,identity or self.identity,self.client)

    def test_exact_read_and_partial_resume_use_both_validators(self):
        origin=Response(body=b'de',headers={'Content-Range':'bytes 13-14/30','Content-Length':'2','ETag':'"v1"'})
        p=self.provider(origin)
        with p.open_file('segment',headers={'Range':'bytes=3-','If-Range':'"v1"'}) as r:
            self.assertEqual(r.headers['Content-Range'],'bytes 3-4/5')
            self.assertEqual(b''.join(r.iter_content()),b'de')
        self.assertTrue(origin.closed)
        h=self.client.open.call_args.kwargs['headers']
        self.assertEqual(h['Range'],'bytes=13-14')
        self.assertEqual(h['If-Match'],'"v1"')
        self.assertEqual(h['If-Range'],'"v1"')

    def test_changed_source_rejected_before_any_body(self):
        for change in ['etag','total','url','ignored','precondition']:
            r=Response();p=self.provider(r)
            if change=='etag':r.headers['ETag']='"v2"'
            if change=='total':r.headers['Content-Range']='bytes 10-14/31'
            if change=='url':r.url='https://cdn.example/other'
            if change=='ignored':r.status_code=200
            if change=='precondition':r.status_code=412
            r.iter_content=Mock(side_effect=AssertionError('must not read'))
            with self.subTest(change=change),self.assertRaises(DASHSourceChanged):p.open_file('segment')
            self.assertTrue(r.closed);r.iter_content.assert_not_called()

    def test_stale_partial_validator_rejected_without_network(self):
        p=self.provider(Response())
        with self.assertRaises(DASHSourceChanged):p.open_file('segment',headers={'Range':'bytes=2-','If-Range':'"old"'})
        self.client.open.assert_not_called()

    def test_identity_and_extent_validation(self):
        for identity in [replace(self.identity,etag=None),replace(self.identity,etag='W/"v1"'),
                         replace(self.identity,total=True),replace(self.identity,total=4)]:
            with self.subTest(identity=identity),self.assertRaises(DASHPlanError):self.provider(Response(),identity)
        for resource in [DASHResource(URL,29,2),DASHResource(URL,None,None),DASHResource(URL,True,2),DASHResource(URL+'/other',0,2)]:
            with self.subTest(resource=resource),self.assertRaises(DASHPlanError):self.provider(Response(),resource=resource)

    def test_retry_status_preserved(self):
        r=Response(status=503,headers={'Retry-After':'120'});p=self.provider(r)
        self.assertIs(p.open_file('segment'),r)
        self.assertFalse(r.closed);r.close()

    def test_owned_http_reads_and_changes(self):
        observed=[];state={'etag':'"v1"'}
        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                observed.append(dict(self.headers))
                # Deliberately ignore If-Match: response validation must catch it.
                self.send_response(206);self.send_header('Content-Range','bytes 13-14/30')
                self.send_header('Content-Length','2');self.send_header('ETag',state['etag'])
                self.end_headers();self.wfile.write(b'de')
            def log_message(self,*args):pass
        server=ThreadingHTTPServer(('127.0.0.1',0),Handler)
        thread=threading.Thread(target=server.serve_forever,daemon=True);thread.start()
        try:
            url=f'http://127.0.0.1:{server.server_port}/file'
            transport=PinnedHTTPClient(allow_private=True,allowed_ports=(server.server_port,))
            class OwnedClient:
                def open(self, source, headers=None):
                    assert source==URL
                    response=transport.open(url,headers=headers)
                    response.url=URL
                    return response
            p=indexed_segment_provider('segment',self.resource,self.identity,OwnedClient())
            with p.open_file('segment',headers={'Range':'bytes=3-','If-Range':'"v1"'}) as r:
                self.assertEqual(b''.join(r.iter_content()),b'de')
            state['etag']='"v2"'
            with self.assertRaises(DASHSourceChanged):p.open_file('segment',headers={'Range':'bytes=3-'})
            self.assertEqual(observed[0]['If-Match'],'"v1"')
            self.assertEqual(observed[0]['Range'],'bytes=13-14')
        finally:server.shutdown();server.server_close();thread.join(3)
