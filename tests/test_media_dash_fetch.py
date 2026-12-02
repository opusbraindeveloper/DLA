import base64
import json
from pathlib import Path
import runpy
import sys
import threading
import unittest
from unittest.mock import patch

from drive_downloader.media_catalog import MediaSelection
from drive_downloader.media_dash import parse_mpd
from drive_downloader.media_dash_binding import DASHOrigin, FIELD
from drive_downloader.media_dash_fetch import DASHFetchedResource, DASHFetchError, fetch_resource, load_dash_plans
from drive_downloader.media_dash_reference import DASHMediaReference
from drive_downloader.media_process import WorkerError
from tests.test_media_dash import BASE, mpd
from tests.test_media_dash_sidx import make_sidx


def reference(body):
    manifest = parse_mpd(body, BASE)
    origins = tuple(DASHOrigin(BASE, rep.key, rep.period_id, rep.adaptation_id,
                              rep.representation_id, manifest.tree_sha256) for rep in manifest.representations)
    info = {'extractor_key': 'Generic', 'id': 'clip', 'title': 'Clip', 'formats': [
        {'format_id': 'chosen', 'ext': 'mp4', 'protocol': 'dash', 'vcodec': 'none', 'acodec': 'aac', FIELD: origins}]}
    return DASHMediaReference.from_extractor(info, MediaSelection('Generic', 'clip', 'original', ('chosen',)))


def message(body=b'abc', total=3, **extra):
    return json.dumps({'ok': True, 'url': BASE, 'body': base64.b64encode(body).decode(),
                       'total': total, 'etag': '"SECRET"', **extra}).encode()


class DASHFetchTests(unittest.TestCase):
    def test_private_supervisor_request_and_response(self):
        with patch('drive_downloader.media_dash_fetch.run_worker', return_value=message()) as run:
            result = fetch_resource(BASE)
        argv, payload = run.call_args.args
        self.assertNotIn('PRIVATE', repr(argv))
        self.assertIn('-I', argv)
        self.assertEqual(json.loads(payload), {'schema_version': 1, 'url': BASE, 'offset': None, 'length': None})
        self.assertEqual((result.body, result.total, result.etag), (b'abc', 3, '"SECRET"'))
        self.assertNotIn('PRIVATE', repr(result))
        self.assertNotIn('SECRET', repr(result))

    def test_invalid_worker_data_and_duplicate_fields_fail_closed(self):
        cases = [b'SECRET', b'[]', b'{"ok":false,"code":"SECRET"}',
                 b'{"ok":true,"ok":false}', message(total=True), message(total=2),
                 message(), message(etag='W/"weak"'), message(url='file:///SECRET'),
                 message(), message(extra='SECRET')]
        # Override serialized body explicitly: message's body argument is bytes.
        cases[6] = json.dumps({'ok': True, 'url': BASE, 'body': '!', 'total': None, 'etag': None}).encode()
        cases[9] = json.dumps({'ok': True, 'url': BASE, 'body': '@@@', 'total': None, 'etag': None}).encode()
        for raw in cases:
            with self.subTest(raw=raw), patch('drive_downloader.media_dash_fetch.run_worker', return_value=raw):
                with self.assertRaises(DASHFetchError) as error:
                    fetch_resource(BASE)
            self.assertEqual(error.exception.code, 'dash_resource_worker_response_invalid')
            self.assertNotIn('SECRET', str(error.exception))

    def test_range_reply_requires_exact_body_and_sufficient_total(self):
        for raw in (message(b'ab', 100), message(b'abc', 12), message(b'abc', None)):
            with self.subTest(raw=raw), patch('drive_downloader.media_dash_fetch.run_worker', return_value=raw):
                with self.assertRaises(DASHFetchError):
                    fetch_resource(BASE, offset=10, length=3)
        with patch('drive_downloader.media_dash_fetch.run_worker', return_value=message(b'abc', 13)):
            self.assertEqual(fetch_resource(BASE, offset=10, length=3).total, 13)

    def test_http_retry_and_refresh_classification(self):
        for status in (403, 410, 429, 503):
            raw = json.dumps({'ok': False, 'code': 'dash_resource_http_retry', 'status': status, 'retry_after': 120}).encode()
            with patch('drive_downloader.media_dash_fetch.run_worker', return_value=raw), self.assertRaises(DASHFetchError) as error:
                fetch_resource(BASE)
            self.assertTrue(error.exception.retryable)
            self.assertEqual(error.exception.refresh_required, status in (403, 410))
            self.assertEqual(error.exception.retry_after, 120)
        for delay in (True, -1, float('nan'), 2**31):
            raw = json.dumps({'ok': False, 'code': 'dash_resource_http_retry', 'status': 503, 'retry_after': delay}).encode()
            with patch('drive_downloader.media_dash_fetch.run_worker', return_value=raw), self.assertRaisesRegex(DASHFetchError, 'worker_response_invalid'):
                fetch_resource(BASE)

    def test_bad_range_does_not_spawn(self):
        for offset, length in ((True, 2), (0, False), (-1, 1), (0, 0), (None, 2), (0, 2**21 + 1)):
            with patch('drive_downloader.media_dash_fetch.run_worker') as run, self.assertRaises(DASHFetchError):
                fetch_resource(BASE, offset=offset, length=length)
            run.assert_not_called()

    def test_actual_worker_rejects_private_network(self):
        with self.assertRaisesRegex(DASHFetchError, 'media_network_policy_rejected'):
            fetch_resource('http://127.0.0.1/private', timeout=5)

    def test_frozen_routing_and_no_gui_dispatch(self):
        with patch.object(sys, 'frozen', True, create=True), patch.object(sys, 'executable', '/trusted/dla'):
            with patch('drive_downloader.media_dash_fetch.run_worker', return_value=message()) as run:
                fetch_resource(BASE)
            self.assertEqual(run.call_args.args[0], ['/trusted/dla', '--media-dash-fetch-worker'])
            with self.assertRaisesRegex(DASHFetchError, 'frozen_worker_unavailable'):
                fetch_resource(BASE, interpreter='/other')
        launcher = Path(__file__).resolve().parents[1] / 'packaging/native-linux/launcher.py'
        with patch.object(sys, 'argv', ['dla', '--media-dash-fetch-worker']), patch(
                'drive_downloader.media_dash_fetch_worker.main', return_value=0) as worker, patch(
                'drive_downloader.__main__.main') as desktop, self.assertRaises(SystemExit) as exited:
            runpy.run_path(str(launcher), run_name='__main__')
        self.assertEqual(exited.exception.code, 0)
        worker.assert_called_once_with()
        desktop.assert_not_called()

    def test_indexed_plan_keeps_final_url_identity_and_checks_extent(self):
        body = mpd(template='<BaseURL>file.mp4</BaseURL><SegmentBase indexRange="20-63"><Initialization range="0-19"/></SegmentBase>')
        index = make_sidx(timescale=1, earliest=0, first_offset=0, entries=((20, 6, True, 1, 0),))
        redirected = 'https://cdn.example/final.mp4?SECRET'
        responses = [DASHFetchedResource(BASE, body, len(body), None), DASHFetchedResource(redirected, index, 100, '"etag"')]
        with patch('drive_downloader.media_dash_fetch.fetch_resource', side_effect=responses) as fetch:
            loaded = reference(body).load_plans()
        self.assertEqual(fetch.call_count, 2)
        self.assertEqual(fetch.call_args.kwargs['offset'], 20)
        self.assertEqual(fetch.call_args.kwargs['length'], 44)
        segment = loaded.plans[0].segments[0]
        self.assertEqual(segment.resource.url, redirected)
        self.assertEqual(segment.initialization.url, redirected)
        self.assertEqual(loaded.indices[0].total, 100)
        self.assertEqual(loaded.indices[0].etag, '"etag"')
        self.assertNotIn('SECRET', repr(loaded))
        responses[1] = DASHFetchedResource(redirected, index, 80, None)
        with patch('drive_downloader.media_dash_fetch.fetch_resource', side_effect=responses):
            with self.assertRaisesRegex(DASHFetchError, 'index_extent_mismatch'):
                reference(body).load_plans()

    def test_index_redirect_does_not_rebase_a_separate_initialization(self):
        body = mpd(template='<BaseURL>file.mp4</BaseURL><SegmentBase indexRange="20-63"><Initialization sourceURL="init.mp4" range="0-19"/></SegmentBase>')
        index = make_sidx(timescale=1, earliest=0, first_offset=0, entries=((20, 6, True, 1, 0),))
        with patch('drive_downloader.media_dash_fetch.fetch_resource', side_effect=[
                DASHFetchedResource(BASE, body, len(body), None), DASHFetchedResource('https://cdn.example/new/file.mp4', index, 100, None)]):
            loaded = reference(body).load_plans()
        self.assertEqual(loaded.plans[0].segments[0].initialization.url, 'https://media.example/manifests/init.mp4')

    def test_repeated_index_across_periods_is_fetched_once(self):
        body = mpd(template='<BaseURL>file.mp4</BaseURL><SegmentBase indexRange="20-63"/>', period_attrs='duration="PT6S"').decode()
        period = body[body.index('<Period'):body.index('</Period>') + len('</Period>')]
        body = body.replace('mediaPresentationDuration="PT6S"', 'mediaPresentationDuration="PT12S"').replace(period, period * 2).encode()
        index = make_sidx(timescale=1, earliest=0, first_offset=0, entries=((20, 6, True, 1, 0),))
        with patch('drive_downloader.media_dash_fetch.fetch_resource', side_effect=[
                DASHFetchedResource(BASE, body, len(body), None), DASHFetchedResource('https://media.example/manifests/file.mp4', index, 100, None)]) as fetch:
            loaded = reference(body).load_plans()
        self.assertEqual(fetch.call_count, 2)
        self.assertEqual(len(loaded.indices), 1)
        self.assertEqual([p.segments[0].timing.visible_start for p in loaded.plans], [0, 6])

    def test_cancellation_deadline_and_track_budgets(self):
        body = mpd()
        ref = reference(body)
        cancelled = threading.Event()
        cancelled.set()
        with patch('drive_downloader.media_dash_fetch.fetch_resource') as fetch, self.assertRaises(WorkerError):
            ref.load_plans(cancel_event=cancelled)
        fetch.assert_not_called()
        with patch('drive_downloader.media_dash_fetch.time.monotonic', side_effect=[0, 0, 2]), patch(
                'drive_downloader.media_dash_fetch.fetch_resource', return_value=DASHFetchedResource(BASE, body, len(body), None)):
            with self.assertRaises(WorkerError):
                ref.load_plans(timeout=1)
        with patch('drive_downloader.media_dash_fetch.MAX_TRACK_SEGMENTS', 2), patch(
                'drive_downloader.media_dash_fetch.fetch_resource', return_value=DASHFetchedResource(BASE, body, len(body), None)):
            with self.assertRaisesRegex(DASHFetchError, 'track_plan_limit'):
                ref.load_plans()


if __name__ == '__main__':
    unittest.main()
