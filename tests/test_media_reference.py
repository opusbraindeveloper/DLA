import copy
import json
import socket
import unittest
from unittest.mock import Mock, patch

from drive_downloader.http_transport import HTTPPolicyError, PinnedHTTPClient
from drive_downloader.media_catalog import MediaCatalogError, MediaSelection
from drive_downloader.media_discovery import MediaDiscoveryError, resolve_direct
from drive_downloader.media_reference import DirectMediaReference


class MediaReferenceTests(unittest.TestCase):
    def setUp(self):
        self.info = {'extractor_key': 'Generic', 'id': 'clip', 'title': 'Clip', 'formats': [
            {'format_id': 'mux', 'ext': 'mp4', 'protocol': 'https', 'vcodec': 'avc1', 'acodec': 'aac',
             'url': 'https://cdn.example.org/video.mp4?signature=PRIVATE_TOKEN',
             'http_headers': {'Referer': 'https://page.example/?PRIVATE_PAGE', 'User-Agent': 'backend-default'}}]}
        self.selection = MediaSelection('Generic', 'clip', 'combined', ('mux',))

    def test_reference_is_ephemeral_and_public_metadata_has_no_access_material(self):
        ref = DirectMediaReference.from_extractor(self.info, self.selection)
        self.assertIn('PRIVATE_TOKEN', ref.url)
        self.assertNotIn('PRIVATE_TOKEN', repr(ref))
        public = json.dumps(ref.public_metadata())
        for secret in ('PRIVATE_TOKEN', 'PRIVATE_PAGE', 'backend-default', 'cdn.example'):
            self.assertNotIn(secret, public)
            self.assertNotIn(secret, repr(ref))

    def test_only_resume_headers_reach_the_pinned_client(self):
        ref = DirectMediaReference.from_extractor(self.info, self.selection)
        client = Mock()
        headers = {'Range': 'bytes=512-', 'If-Range': '"etag"'}
        self.assertIs(ref.open(client, headers), client.open.return_value)
        client.open.assert_called_once_with(ref.url, headers=headers)
        for key in ('Cookie', 'Referer', 'Authorization', 'User-Agent'):
            with self.subTest(key=key), self.assertRaises(HTTPPolicyError):
                ref.open(client, {key: 'SECRET'})
        self.assertEqual(client.open.call_count, 1)

    def test_changed_identity_and_missing_selection_do_not_fall_back(self):
        for field, value, code in [('id', 'other', 'media_selection_source_changed'),
                                   ('formats', [dict(self.info['formats'][0], format_id='other')], 'media_selection_format_unavailable')]:
            info = dict(self.info, **{field: value})
            with self.assertRaises(MediaCatalogError) as caught:
                DirectMediaReference.from_extractor(info, self.selection)
            self.assertEqual(caught.exception.code, code)

    def test_drm_segmented_and_merge_require_explicit_future_backends(self):
        for changes, code in [({'has_drm': True}, 'media_drm_unsupported'),
                              ({'protocol': 'm3u8_native'}, 'media_segmented_required')]:
            info = copy.deepcopy(self.info); info['formats'][0].update(changes)
            with self.assertRaises(MediaCatalogError) as caught:
                DirectMediaReference.from_extractor(info, self.selection)
            self.assertEqual(caught.exception.code, code)
        info = dict(self.info, formats=[dict(self.info['formats'][0], format_id='v', acodec='none'),
                                       dict(self.info['formats'][0], format_id='a', vcodec='none')])
        with self.assertRaises(MediaCatalogError) as caught:
            DirectMediaReference.from_extractor(info, MediaSelection('Generic', 'clip', 'combined', ('v', 'a')))
        self.assertEqual(caught.exception.code, 'media_merge_required')

    def test_backend_credentials_fragments_and_unknown_headers_are_rejected(self):
        for where in ('top', 'format'):
            for field, value in [('cookies', 'SECRET'), ('http_headers', {'Cookie': 'SECRET'}),
                                 ('http_headers', {'X-Custom': 'SECRET'})]:
                info = copy.deepcopy(self.info)
                target = info if where == 'top' else info['formats'][0]
                target[field] = value
                with self.subTest(where=where, field=field), self.assertRaises(MediaCatalogError) as caught:
                    DirectMediaReference.from_extractor(info, self.selection)
                self.assertNotIn('SECRET', str(caught.exception))
        for field in ('fragments', 'manifest_url'):
            info = copy.deepcopy(self.info); info['formats'][0][field] = 'SECRET'
            with self.assertRaises(MediaCatalogError):
                DirectMediaReference.from_extractor(info, self.selection)

    def test_private_address_is_revalidated_at_connection_without_socket(self):
        ref = DirectMediaReference.from_extractor(self.info, self.selection)
        resolver = Mock(return_value=[(socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, '', ('127.0.0.1', 443))])
        with patch('socket.socket') as sock, self.assertRaises(HTTPPolicyError):
            ref.open(PinnedHTTPClient(resolver=resolver))
        sock.assert_not_called()

    def test_malformed_or_credentialed_urls_fail_without_disclosing_tokens(self):
        for url in ('file:///SECRET', 'https://user:SECRET@example.org/', 'https://example.org:9000/SECRET'):
            info = copy.deepcopy(self.info); info['formats'][0]['url'] = url
            with self.assertRaises(HTTPPolicyError) as caught:
                DirectMediaReference.from_extractor(info, self.selection)
            self.assertNotIn('SECRET', str(caught.exception))

    def test_supervised_resolution_validates_worker_selection_and_returns_private_object(self):
        ref = DirectMediaReference.from_extractor(self.info, self.selection)
        response = dict(ok=True, catalog=ref.catalog.to_dict(), selection=self.selection.to_dict(), transfer_url=ref.url)
        with patch('drive_downloader.media_discovery.run_worker', return_value=json.dumps(response).encode()) as worker:
            resolved = resolve_direct('https://page.example/', self.selection, backend_wheel='/trusted/backend.whl')
        self.assertEqual(resolved.url, ref.url)
        self.assertEqual(json.loads(worker.call_args.args[1])['selection'], self.selection.to_dict())
        response['selection']['mode'] = 'original'
        with patch('drive_downloader.media_discovery.run_worker', return_value=json.dumps(response).encode()):
            with self.assertRaises(MediaDiscoveryError) as caught:
                resolve_direct('https://page.example/', self.selection, backend_wheel='/trusted/backend.whl')
        self.assertEqual(str(caught.exception), 'media_worker_response_invalid')

    def test_one_track_resolution_still_validates_the_whole_saved_pair(self):
        info=dict(self.info, formats=[dict(self.info['formats'][0],format_id='v',acodec='none'),
                                     dict(self.info['formats'][0],format_id='a',vcodec='none')])
        selection=MediaSelection('Generic','clip','combined',('a','v'))
        reference=DirectMediaReference.from_extractor(info,selection,format_id='v')
        self.assertEqual(reference.selection,selection)
        self.assertEqual(reference.format_id,'v')
        self.assertNotIn('PRIVATE_TOKEN',repr(reference))
        info['formats']=info['formats'][:1]
        with self.assertRaises(MediaCatalogError):
            DirectMediaReference.from_extractor(info,selection,format_id='v')

    def test_worker_cannot_return_another_track_from_the_saved_pair(self):
        info=dict(self.info, formats=[dict(self.info['formats'][0],format_id='v',acodec='none'),
                                     dict(self.info['formats'][0],format_id='a',vcodec='none')])
        selection=MediaSelection('Generic','clip','combined',('a','v'))
        reference=DirectMediaReference.from_extractor(info,selection,format_id='v')
        response=dict(ok=True,catalog=reference.catalog.to_dict(),selection=selection.to_dict(),
                      transfer_url=reference.url,format_id='a')
        with patch('drive_downloader.media_discovery.run_worker',return_value=json.dumps(response).encode()), self.assertRaises(MediaDiscoveryError):
            resolve_direct('https://page.example/',selection,format_id='v',backend_wheel='/trusted/backend.whl')
