import copy
import json
import unittest
import xml.etree.ElementTree as ET
from unittest.mock import Mock, patch

from drive_downloader.http_transport import HTTPPolicyError
from drive_downloader.media_catalog import MediaCatalogError, MediaSelection
from drive_downloader.media_dash import parse_mpd, plan_representation
from drive_downloader.media_dash_binding import DASHOrigin, FIELD
from drive_downloader.media_dash_reference import DASHMediaReference
from drive_downloader.media_discovery import MediaDiscoveryError, resolve_dash
from tests.test_media_dash import BASE, mpd


class DASHReferenceTests(unittest.TestCase):
    def setUp(self):
        self.body = mpd(period_attrs='id="PRIVATE_PERIOD"')
        rep = parse_mpd(self.body, BASE)
        self.origin = DASHOrigin(BASE, (0, 0, 0), 'PRIVATE_PERIOD', 'audio', 'en', rep.tree_sha256)
        self.info = {'extractor_key': 'Generic', 'id': 'clip', 'title': 'Clip', 'formats': [
            {'format_id': 'opaque-choice', 'ext': 'mp4', 'protocol': 'dash', 'vcodec': 'none',
             'acodec': 'mp4a.40.2', 'url': 'https://wrong.example/WRONG',
             'fragments': [{'url': 'file:///WRONG'}], FIELD: (self.origin,)}]}
        self.selection = MediaSelection('Generic', 'clip', 'original', ('opaque-choice',))
        self.ref = DASHMediaReference.from_extractor(self.info, self.selection)

    def test_exact_binding_ignores_backend_url_and_fragments(self):
        reps = self.ref.bind_manifest(self.body, response_url=BASE)
        self.assertEqual([rep.representation_id for rep in reps], ['en'])
        plan = plan_representation(reps[0])
        self.assertEqual(len(plan.segments), 3)
        self.assertNotIn('WRONG', repr(plan))
        self.assertEqual(self.ref.url, BASE)
        for value in ('PRIVATE', 'PRIVATE_PERIOD', 'tree_sha256', FIELD):
            self.assertNotIn(value, json.dumps(self.ref.public_metadata()))
            self.assertNotIn(value, repr(self.ref))

    def test_body_or_key_identity_change_requires_new_resolution(self):
        for body in (self.body.replace(b'PT6S', b'PT8S'),
                     self.body.replace(b'id="en"', b'id="other"')):
            with self.subTest(body=body), self.assertRaisesRegex(MediaCatalogError, 'manifest_changed'):
                self.ref.bind_manifest(body, response_url=BASE)
        payload = self.ref.private_payload()
        payload[0]['representation_id'] = 'wrong'
        ref = DASHMediaReference.from_payload(self.ref.catalog, self.selection, BASE, None, payload)
        with self.assertRaisesRegex(MediaCatalogError, 'manifest_changed'):
            ref.bind_manifest(self.body, response_url=BASE)

    def test_redirect_cannot_silently_change_base(self):
        with self.assertRaisesRegex(MediaCatalogError, 'redirect_pending'):
            self.ref.bind_manifest(self.body, response_url='https://other.example/main.mpd')

    def test_final_response_url_is_required_and_validated(self):
        with self.assertRaises(TypeError):
            self.ref.bind_manifest(self.body)
        for url in (None, 'file:///SECRET', 'https://user:SECRET@example.org/'):
            with self.subTest(url=url), self.assertRaises(HTTPPolicyError):
                self.ref.bind_manifest(self.body, response_url=url)

    def test_namespace_prefix_registry_does_not_change_identity(self):
        with patch.dict(ET._namespace_map):
            ET.register_namespace('otherprefix', 'urn:mpeg:dash:schema:mpd:2011')
            self.assertEqual(self.ref.bind_manifest(self.body, response_url=BASE)[0].representation_id, 'en')

    def test_no_direct_open_or_missing_provenance_fallback(self):
        client = Mock()
        with self.assertRaises(HTTPPolicyError):
            self.ref.open(client)
        client.open.assert_not_called()
        info = copy.deepcopy(self.info)
        del info['formats'][0][FIELD]
        with self.assertRaisesRegex(MediaCatalogError, 'binding_unavailable'):
            DASHMediaReference.from_extractor(info, self.selection)

    def test_payload_bounds_order_and_exact_fields(self):
        baseline = self.ref.private_payload()
        bad = [[], baseline * 2, baseline * 129]
        for key, value in [('key', [True, 0, 0]), ('key', [128, 0, 0]),
                           ('key', [0, 0]), ('tree_sha256', 'SECRET'),
                           ('period_id', ''), ('period_id', 'SECRET\n'), ('extra', 'SECRET')]:
            item = copy.deepcopy(baseline)
            item[0][key] = value
            bad.append(item)
        for payload in bad:
            with self.subTest(payload=payload), self.assertRaises(MediaCatalogError) as error:
                DASHMediaReference.from_payload(self.ref.catalog, self.selection, BASE, None, payload)
            self.assertNotIn('SECRET', str(error.exception))

    def test_supervised_payload_preserves_selected_id(self):
        response = {'ok': True, 'catalog': self.ref.catalog.to_dict(), 'selection': self.selection.to_dict(),
                    'transfer_url': self.ref.url, 'dash_origins': self.ref.private_payload(), 'delivery': 'dash'}
        with patch('drive_downloader.media_discovery.run_worker', return_value=json.dumps(response).encode()) as worker:
            ref = resolve_dash('https://media.example/page', self.selection, backend_wheel='/trusted/wheel')
        self.assertEqual(ref.origins, self.ref.origins)
        request = json.loads(worker.call_args.args[1])
        self.assertEqual(request['delivery'], 'dash')
        self.assertEqual(request['selection']['format_ids'], ['opaque-choice'])
        self.assertNotIn('PRIVATE', repr(worker.call_args.args[0]))
        for field, value in [('delivery', 'hls'), ('dash_origins', []),
                             ('selection', {**self.selection.to_dict(), 'format_ids': ['other']})]:
            wrong = {**response, field: value}
            with patch('drive_downloader.media_discovery.run_worker', return_value=json.dumps(wrong).encode()):
                with self.assertRaises(MediaDiscoveryError):
                    resolve_dash('https://media.example/page', self.selection, backend_wheel='/trusted/wheel')


if __name__ == '__main__':
    unittest.main()
