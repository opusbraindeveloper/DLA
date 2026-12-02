import hashlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import re
import tempfile
import threading
import unittest
from unittest.mock import Mock

import requests
from requests.structures import CaseInsensitiveDict
from drive_downloader.engine import Engine
from drive_downloader.errors import AppError
from drive_downloader.http_transport import HTTPPolicyError, PinnedHTTPClient
from drive_downloader.media_hls import HLSResource
from drive_downloader.media_segments import SegmentProvider,SegmentReferenceExpired
from tests.test_engine import FakeProvider, wait_for


class Response:
    def __init__(self,status=206,body=b'abcde',headers=None):
        self.status_code=status;self.body=body;self.closed=False
        self.headers=CaseInsensitiveDict(headers or {'Content-Range':'bytes 10-14/30','Content-Length':'5','ETag':'"v1"'})
    def iter_content(self,chunk_size):yield self.body
    def close(self):self.closed=True


class SegmentRangeTests(unittest.TestCase):
    def provider(self,response):
        self.client=Mock(open=Mock(return_value=response))
        return SegmentProvider('one',HLSResource('https://cdn.example/a?SECRET',10,5),self.client)

    def test_translates_exact_response_and_preserves_validator(self):
        origin=Response();provider=self.provider(origin)
        with provider.open_file('one') as response:
            self.assertEqual(response.headers['Content-Range'],'bytes 0-4/5')
            self.assertEqual(response.headers['ETag'],'"v1"')
            self.assertEqual(b''.join(response.iter_content(10)),b'abcde')
        self.assertTrue(origin.closed)
        self.assertEqual(self.client.open.call_args.kwargs['headers']['Range'],'bytes=10-14')

    def test_relative_resume_translates_to_absolute_range(self):
        provider=self.provider(Response(body=b'de',headers={'Content-Range':'bytes 13-14/30','Content-Length':'2'}))
        with provider.open_file('one',headers={'Range':'bytes=3-','If-Range':'"v1"'}) as response:
            self.assertEqual(response.headers['Content-Range'],'bytes 3-4/5')
        self.assertEqual(self.client.open.call_args.kwargs['headers']['Range'],'bytes=13-14')
        self.assertEqual(self.client.open.call_args.kwargs['headers']['If-Range'],'"v1"')

    def test_wrong_range_length_encoding_or_ignored_range_close_before_body(self):
        for response in (Response(status=200),Response(headers={'Content-Range':'bytes 9-13/30'}),
                         Response(headers={'Content-Range':'bytes 10-14/14'}),
                         Response(headers={'Content-Range':'bytes 10-14/30','Content-Length':'6'}),
                         Response(headers={'Content-Range':'bytes 10-14/30','Content-Encoding':'gzip'})):
            with self.subTest(headers=response.headers),self.assertRaises(AppError):
                self.provider(response).open_file('one')
            self.assertTrue(response.closed)

    def test_changed_if_range_and_complete_partial_signal_reset(self):
        origin=Response(status=200);provider=self.provider(origin)
        with provider.open_file('one',headers={'Range':'bytes=2-','If-Range':'"old"'}) as response:
            self.assertEqual(response.status_code,416)
        self.assertTrue(origin.closed)
        self.client.reset_mock()
        with provider.open_file('one',headers={'Range':'bytes=5-'}) as response:
            self.assertEqual(response.status_code,416)
        self.client.open.assert_not_called()

    def test_expired_reference_closes_response_and_preserves_wait(self):
        for status in (403,410):
            for bounded in (False,True):
                origin=Response(status=status,headers={'Retry-After':'120'})
                client=Mock(open=Mock(return_value=origin))
                resource=HLSResource('https://cdn.example/a',10,5) if bounded else HLSResource('https://cdn.example/a')
                with self.assertRaises(SegmentReferenceExpired) as caught:
                    SegmentProvider('one',resource,client).open_file('one')
                self.assertEqual(caught.exception.retry_after,120)
                self.assertTrue(origin.closed)

    def test_retries_preserve_http_response(self):
        origin=Response(status=503,headers={'Retry-After':'120'})
        response=self.provider(origin).open_file('one')
        self.assertIs(response,origin)
        self.assertEqual(response.headers['Retry-After'],'120')

    def test_truncated_and_excess_bodies_are_not_accepted(self):
        for body,error in ((b'ab',requests.ConnectionError),(b'abcdef',AppError)):
            origin=Response(body=body)
            with self.subTest(body=body),self.assertRaises(error):
                with self.provider(origin).open_file('one') as response:list(response.iter_content(20))
            self.assertTrue(origin.closed)

    def test_binding_and_headers_cannot_expand_authority(self):
        provider=self.provider(Response())
        for headers in ({'Cookie':'SECRET'},{'Range':'bytes=1-2'},{'Range':'bytes=-2'},{'range':'bytes=0-','Range':'bytes=1-'}):
            with self.assertRaises(HTTPPolicyError):provider.open_file('one',headers=headers)
        with self.assertRaises(AppError):provider.open_file('other')
        self.client.open.assert_not_called()

    def test_full_resource_uses_existing_client_without_range_translation(self):
        origin=Response(status=200);client=Mock(open=Mock(return_value=origin))
        provider=SegmentProvider('one',HLSResource('https://cdn.example/init'),client)
        self.assertIs(provider.open_file('one'),origin)
        client.open.assert_called_once_with('https://cdn.example/init',headers={})


class SegmentWriterTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory();self.addCleanup(self.temp.cleanup)
        self.root=Path(self.temp.name);self.payload=bytes(range(256))*10
        self.start,self.length=300,500;self.seen=[];self.request_paths=[];self.expired_paths=set();self.etag='"v1"';owner=self
        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                owner.seen.append(dict(self.headers))
                owner.request_paths.append(self.path)
                if self.path in owner.expired_paths:
                    self.send_response(410);self.end_headers();return
                match=re.fullmatch(r'bytes=(\d+)-(\d+)',self.headers.get('Range',''))
                if self.headers.get('If-Range',owner.etag)!=owner.etag:
                    self.send_response(200);body=owner.payload
                elif match:
                    start,end=map(int,match.groups());body=owner.payload[start:end+1]
                    self.send_response(206);self.send_header('Content-Range',f'bytes {start}-{end}/{len(owner.payload)}')
                else:self.send_response(200);body=owner.payload
                self.send_header('Content-Length',str(len(body)))
                if owner.etag is not None:self.send_header('ETag',owner.etag)
                self.end_headers();self.wfile.write(body)
            def log_message(self,*args):pass
        self.server=ThreadingHTTPServer(('127.0.0.1',0),Handler)
        self.thread=threading.Thread(target=self.server.serve_forever,daemon=True);self.thread.start()
        pinned=PinnedHTTPClient(allow_private=True,allowed_ports=(self.server.server_port,))
        class Client:
            def open(inner,url,headers=None):
                return pinned.open(url.replace('http://127.0.0.1/',f'http://127.0.0.1:{self.server.server_port}/'),headers=headers)
        adapter=SegmentProvider('segment',HLSResource('http://127.0.0.1/media?SECRET',self.start,self.length),Client())
        self.provider=FakeProvider(self.server,[{'id':'segment','name':'segment.bin','kind':'file','size':self.length,'resource_key':None}])
        self.provider.open_file=adapter.open_file
        self.engine=Engine(self.root/'jobs.db',self.provider)
        self.job=self.engine.create('fixture',str(self.root))
        wait_for(lambda:self.engine.get(self.job['id'])['state']=='ready')
        self.row=self.engine.db.rows('SELECT * FROM files')[0]

    def tearDown(self):
        self.engine.close();self.server.shutdown();self.server.server_close();self.thread.join(3)

    def prepare(self,etag='"v1"'):
        prefix=self.payload[self.start:self.start+100]
        (Path(self.job['destination'])/f'.gdd-{self.row["id"]}.part').write_bytes(prefix)
        self.engine.db.execute('UPDATE files SET bytes=?,prefix_hash=?,etag=? WHERE id=?',
            (len(prefix),hashlib.sha256(prefix).hexdigest(),etag,self.row['id']))
        self.engine.close();self.engine=Engine(self.root/'jobs.db',self.provider)

    def run_to_completion(self):
        self.engine.start();self.engine.action(self.job['id'],'start')
        wait_for(lambda:self.engine.get(self.job['id'])['state']=='completed')
        final=Path(self.job['destination'])/'segment.bin'
        self.assertEqual(final.read_bytes(),self.payload[self.start:self.start+self.length])
        with self.engine.db.mutex:self.assertNotIn('SECRET','\n'.join(self.engine.db.conn.iterdump()))

    def test_shared_writer_exact_segment(self):
        self.run_to_completion()
        self.assertEqual(self.seen[0]['Range'],'bytes=300-799')

    def test_shared_writer_reopens_and_resumes_segment_prefix(self):
        self.prepare();self.run_to_completion()
        self.assertEqual(self.seen[0]['Range'],'bytes=400-799')
        self.assertEqual(self.seen[0]['If-Range'],'"v1"')

    def test_uncommitted_tail_resumes_verified_checkpoint(self):
        self.prepare()
        part=Path(self.job['destination'])/f'.gdd-{self.row["id"]}.part'
        with part.open('ab') as stream:stream.write(self.payload[400:460])
        self.run_to_completion()
        self.assertEqual(self.seen[0]['Range'],'bytes=400-799')

    def test_corrupted_checkpoint_with_tail_restarts_safely(self):
        self.prepare()
        part=Path(self.job['destination'])/f'.gdd-{self.row["id"]}.part'
        part.write_bytes(b'X'+part.read_bytes()[1:]+self.payload[400:460])
        self.run_to_completion()
        self.assertEqual(self.seen[0]['Range'],'bytes=300-799')

    def test_changed_etag_resets_partial_before_retry(self):
        self.prepare();self.etag='"v2"'
        self.engine.start();self.engine.action(self.job['id'],'start')
        wait_for(lambda:self.engine.db.rows("SELECT id FROM files WHERE state='pending' AND bytes=0 AND next_attempt>0"))
        self.engine.db.execute('UPDATE files SET next_attempt=0')
        wait_for(lambda:self.engine.get(self.job['id'])['state']=='completed')
        self.assertEqual([r['Range'] for r in self.seen],['bytes=400-799','bytes=300-799'])
        self.assertEqual((Path(self.job['destination'])/'segment.bin').read_bytes(),self.payload[300:800])
