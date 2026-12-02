import copy
import json
import unittest
from unittest.mock import Mock, patch

from drive_downloader.http_transport import HTTPPolicyError
from drive_downloader.media_catalog import MediaCatalogError, MediaSelection
from drive_downloader.media_discovery import MediaDiscoveryError, resolve_hls, resolve_direct
from drive_downloader.media_reference import HLSMediaReference


class HLSReferenceTests(unittest.TestCase):
    def setUp(self):
        self.info={'extractor_key':'Generic','id':'clip','title':'Clip','formats':[
            {'format_id':'720','ext':'mp4','protocol':'m3u8_native','vcodec':'avc1','acodec':'aac',
             'url':'https://cdn.example/720.m3u8?SECRET','manifest_url':'https://cdn.example/master.m3u8',
             'fragments':[{'url':'file:///ignored'}]}]}
        self.selection=MediaSelection('Generic','clip','combined',('720',))

    def reference(self):return HLSMediaReference.from_extractor(self.info,self.selection)

    def test_selected_manifest_only_and_no_url_in_public_metadata(self):
        reference=self.reference()
        self.assertEqual(reference.url,self.info['formats'][0]['url'])
        self.assertNotIn('SECRET',repr(reference))
        self.assertNotIn('cdn.example',json.dumps(reference.public_metadata()))
        with self.assertRaises(HTTPPolicyError):reference.open(Mock())

    def test_load_plan_uses_manifest_parser(self):
        reference=self.reference()
        with patch('drive_downloader.media_hls.load_hls_plan',return_value='plan') as fetch:
            self.assertEqual(reference.load_plan(),'plan')
            fetch.assert_called_once_with(reference.url,timeout=30,cancel_event=None,interpreter=None)

    def test_wrong_delivery_drm_and_credential_headers_rejected(self):
        for fields in ({'protocol':'https'},{'has_drm':True},{'http_headers':{'Authorization':'SECRET'}},
                       {'cookies':'SECRET'},{'url':'file:///SECRET'}):
            changed=copy.deepcopy(self.info);changed['formats'][0].update(fields)
            with self.subTest(fields=fields),self.assertRaises((MediaCatalogError,HTTPPolicyError)):
                HLSMediaReference.from_extractor(changed,self.selection)

    def test_entire_selection_is_checked_before_resolving_track(self):
        selection=MediaSelection('Generic','clip','combined',('720','audio'))
        with self.assertRaises(MediaCatalogError):HLSMediaReference.from_extractor(self.info,selection,'720')

    def response(self):
        ref=self.reference()
        return dict(ok=True,catalog=ref.catalog.to_dict(),selection=self.selection.to_dict(),
                    transfer_url=ref.url,delivery='hls')

    def test_supervised_contract_requires_delivery_and_preserves_selection(self):
        with patch('drive_downloader.media_discovery.run_worker',return_value=json.dumps(self.response()).encode()) as run:
            result=resolve_hls('https://page.example/',self.selection,backend_wheel='/trusted/backend.whl')
        self.assertIsInstance(result,HLSMediaReference)
        self.assertEqual(json.loads(run.call_args.args[1])['delivery'],'hls')
        self.assertNotIn('SECRET',repr(run.call_args.args[0]))

    def test_wrong_or_missing_delivery_is_rejected(self):
        for delivery in ('direct',None):
            response=self.response()
            if delivery is None:response.pop('delivery')
            else:response['delivery']=delivery
            with patch('drive_downloader.media_discovery.run_worker',return_value=json.dumps(response).encode()):
                with self.assertRaises(MediaDiscoveryError):resolve_hls('https://page.example/',self.selection,backend_wheel='/trusted/backend.whl')

    def test_direct_resolution_cannot_accept_hls_response(self):
        response=self.response();response.pop('delivery')
        with patch('drive_downloader.media_discovery.run_worker',return_value=json.dumps(response).encode()):
            with self.assertRaises(MediaDiscoveryError):resolve_direct('https://page.example/',self.selection,backend_wheel='/trusted/backend.whl')

    def test_other_track_response_is_rejected(self):
        response=self.response();response['format_id']='other'
        with patch('drive_downloader.media_discovery.run_worker',return_value=json.dumps(response).encode()):
            with self.assertRaises(MediaDiscoveryError):resolve_hls('https://page.example/',self.selection,format_id='720',backend_wheel='/trusted/backend.whl')
