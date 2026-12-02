import hashlib
import threading
import unittest
from unittest.mock import Mock

from drive_downloader.http_transport import StreamingResponse
from drive_downloader.media_hls import HLSResource,HLSPlanError
from drive_downloader.media_process import WorkerError
from drive_downloader.media_segment_verify import verify_remote_segment
from drive_downloader.provider import ProviderTemporaryError
from tests import test_media_segments as fixture
from tests.test_http_transport import raw_response


class Response(fixture.Response):
    def __enter__(self):return self
    def __exit__(self,*args):self.close()


class RemoteSegmentTests(unittest.TestCase):
    def row(self,data=b'abcde',state='completed'):
        digest=hashlib.sha256(data).hexdigest()
        return dict(source_id='segment',bytes=len(data),size=5,state=state,local_hash=digest,prefix_hash=digest)

    def client(self,body=b'abcde',status=200,headers=None):
        response=Response(status=status,body=body,headers=headers or {'ETag':'"new"','Content-Length':'5'})
        return Mock(open=Mock(return_value=response)),response

    def test_complete_hash_and_partial_prefix_accept_new_validator(self):
        resource=HLSResource('https://example.org/segment?NEW')
        for row in (self.row(),self.row(b'abc',state='pending')):
            client,response=self.client()
            counted=[]
            self.assertEqual(verify_remote_segment(row,resource,client,on_bytes=counted.append),'"new"')
            self.assertEqual(sum(counted),5)
            self.assertTrue(response.closed)

    def test_changed_body_length_or_prefix_is_rejected(self):
        resource=HLSResource('https://example.org/segment')
        for body,headers in ((b'xbcde',None),(b'abcdeX',None),(b'abc',{'Content-Length':'3'})):
            client,response=self.client(body=body,headers=headers)
            with self.assertRaises(HLSPlanError):verify_remote_segment(self.row(),resource,client)
            self.assertTrue(response.closed)

    def test_pinned_prefix_verification_reads_no_suffix_across_chunks(self):
        prefix = b'a' * (256 * 1024 + 17)
        body = prefix + b'bytes not needed for prefix verification'
        raw = raw_response(body, status=206, headers={
            'Content-Range': f'bytes 10-{9 + len(body)}/{100 + len(body)}', 'ETag': '"new"'})
        raw.read = Mock(wraps=raw.read)
        response = StreamingResponse(raw, Mock())
        client = Mock(open=Mock(return_value=response))
        row = dict(self.row(prefix, state='pending'), size=len(body))
        counted = []
        resource = HLSResource('https://example.org/segment', 10, len(body))
        self.assertEqual(verify_remote_segment(row, resource, client, on_bytes=counted.append), '"new"')
        self.assertEqual(counted, [256 * 1024, 17])
        self.assertEqual([call.args[0] for call in raw.read.call_args_list], counted)
        self.assertTrue(response._closed)

    def test_range_resource_hashes_only_selected_bytes(self):
        client,response=self.client(status=206,headers={'Content-Range':'bytes 10-14/30','Content-Length':'5','ETag':'"range"'})
        resource=HLSResource('https://example.org/segment',10,5)
        self.assertEqual(verify_remote_segment(self.row(),resource,client),'"range"')
        self.assertEqual(client.open.call_args.kwargs['headers']['Range'],'bytes=10-14')

    def test_empty_pending_needs_no_network_and_cancel_prevents_open(self):
        client,response=self.client();resource=HLSResource('https://example.org/segment')
        self.assertIsNone(verify_remote_segment(self.row(b'',state='pending'),resource,client))
        cancel=threading.Event();cancel.set()
        with self.assertRaises(WorkerError):verify_remote_segment(self.row(),resource,client,cancel_event=cancel)
        client.open.assert_not_called()

    def test_retry_after_survives_revalidation_failure(self):
        client,response=self.client(status=503,headers={'Retry-After':'120'})
        with self.assertRaises(ProviderTemporaryError) as caught:
            verify_remote_segment(self.row(),HLSResource('https://example.org/segment'),client)
        self.assertEqual(caught.exception.retry_after,120)
        self.assertTrue(response.closed)
