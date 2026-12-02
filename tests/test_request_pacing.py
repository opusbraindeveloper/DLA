import os
import sys
from threading import Event
import unittest
from unittest.mock import Mock, patch

import requests

from drive_downloader.http_transport import HTTPPolicyError, PinnedHTTPClient
from drive_downloader.media_process import WorkerError, run_worker
from drive_downloader.provider import Provider
from drive_downloader.request_pacing import (HostPacer, HTTPHostDeferred, HTTPRedirectDelay,
                                            request_cancellation_check, retry_after_delay, wait_for_http_host)
from tests.test_http_transport import answer, raw_response


class Clock:
    def __init__(self):
        self.now = 0

    def monotonic(self):
        return self.now

    def sleep(self, delay):
        self.now += delay


class HostPacingTests(unittest.TestCase):
    def setUp(self):
        self.clock = Clock()
        self.pacer = HostPacer(clock=self.clock.monotonic, sleep=self.clock.sleep)
        self.override = patch('drive_downloader.request_pacing._PACER', self.pacer)
        self.override.start()
        self.addCleanup(self.override.stop)

    def test_two_clients_share_the_actual_redirect_host_budget(self):
        connection = Mock()
        connection.getresponse.side_effect = [
            raw_response(status=302, headers={'Location': 'https://files.example/one'}),
            raw_response(b'a'),
            raw_response(status=302, headers={'Location': 'https://FILES.example./two'}),
            raw_response(b'b'),
            raw_response(b'c'),
        ]
        calls = []

        def connect(host, _port, _address, **_options):
            calls.append((host, self.clock.now))
            return connection

        first = PinnedHTTPClient(resolver=Mock(return_value=[answer('8.8.8.8')]))
        second = PinnedHTTPClient(resolver=Mock(return_value=[answer('8.8.8.8')]))
        with patch('drive_downloader.http_transport._PinnedConnection', side_effect=connect):
            for client, url, expected in (
                (first, 'https://start.example/file', b'a'),
                (second, 'https://other.example/file', b'b'),
                (first, 'http://files.example/three', b'c'),
            ):
                with client.open(url) as result:
                    self.assertEqual(b''.join(result.iter_content()), expected)
        self.assertEqual(calls, [('start.example', 0), ('files.example', 0), ('other.example', 0),
                                 ('files.example', 0.1), ('files.example', 0.2)])

    def test_cancelled_wait_does_not_open_connection_or_reserve_extra_slot(self):
        wait_for_http_host('files.example')
        resolver = Mock(return_value=[answer('8.8.8.8')])
        client = PinnedHTTPClient(resolver=resolver)

        class Cancelled(Exception):
            pass

        def check():
            if self.clock.now >= 0.05:
                raise Cancelled()

        with (request_cancellation_check(check),
              patch('drive_downloader.http_transport._PinnedConnection') as factory,
              self.assertRaises(Cancelled)):
            client.open('https://files.example/signed?key=fixture')
        factory.assert_not_called()
        wait_for_http_host('files.example')
        self.assertEqual(self.clock.now, 0.1)

    def test_rejected_redirect_does_not_take_a_slot(self):
        # The second lookup is blocked before a hostname reservation or connect.
        resolver = Mock(side_effect=[[answer('8.8.8.8')], [answer('127.0.0.1')]])
        connection = Mock()
        connection.getresponse.return_value = raw_response(
            status=302, headers={'Location': 'https://private.example/file'})
        client = PinnedHTTPClient(resolver=resolver)
        with (patch('drive_downloader.http_transport._PinnedConnection', return_value=connection) as factory,
              self.assertRaises(HTTPPolicyError)):
            client.open('https://valid.example/file')
        self.assertEqual(factory.call_count, 1)
        wait_for_http_host('private.example')
        self.assertEqual(self.clock.now, 0)

    def test_redirect_retry_after_waits_and_keeps_other_hosts_independent(self):
        connection = Mock()
        connection.getresponse.side_effect = [
            raw_response(status=302, headers={'Location': 'https://files.example/file', 'Retry-After': '2'}),
            raw_response(b'a')]
        starts = []

        def connect(host, *_args, **_kwargs):
            starts.append((host, self.clock.now))
            return connection

        client = PinnedHTTPClient(resolver=Mock(return_value=[answer('8.8.8.8')]))
        with patch('drive_downloader.http_transport._PinnedConnection', side_effect=connect):
            with client.open('https://start.example/file') as result:
                self.assertEqual(b''.join(result.iter_content()), b'a')
        self.assertEqual(starts, [('start.example', 0), ('files.example', 2)])

    def test_redirect_delay_outside_window_closes_without_requesting_destination(self):
        response = raw_response(status=302, headers={'Location': 'https://files.example/?secret=fixture',
                                                     'Retry-After': '31'})
        connection = Mock()
        connection.getresponse.return_value = response
        client = PinnedHTTPClient(resolver=Mock(return_value=[answer('8.8.8.8')]))
        with (patch('drive_downloader.http_transport._PinnedConnection', return_value=connection) as factory,
              self.assertRaises(HTTPRedirectDelay) as caught):
            client.open('https://start.example/file')
        self.assertEqual(factory.call_count, 1)
        connection.close.assert_called_once()
        self.assertEqual(caught.exception.diagnostic.code, 'transfer_http_redirect_delay')
        self.assertNotIn('fixture', str(caught.exception))

    def test_throttled_destination_is_shared_by_independent_redirect_origins(self):
        connection = Mock()
        connection.getresponse.side_effect = [
            raw_response(status=302, headers={'Location': 'https://files.example/one'}),
            raw_response(status=429, headers={'Retry-After': '120'}),
            raw_response(status=302, headers={'Location': 'https://files.example/two'}),
            raw_response(b'healthy'),
        ]
        client = PinnedHTTPClient(resolver=Mock(return_value=[answer('8.8.8.8')]))
        with patch('drive_downloader.http_transport._PinnedConnection', return_value=connection) as factory:
            with client.open('https://start.example/one') as throttled:
                self.assertEqual(throttled.status_code, 429)
                self.assertEqual(throttled.redirect_host_retry_after, 120)
            with self.assertRaises(HTTPHostDeferred) as caught:
                client.open('https://other.example/two')
            self.assertEqual(caught.exception.retry_after, 120)
            self.assertEqual(factory.call_count, 3)
            with client.open('https://unrelated.example/three') as healthy:
                self.assertEqual(b''.join(healthy.iter_content()), b'healthy')
        self.assertEqual(self.clock.now, 0)

    def test_retry_after_date_and_integer_have_unambiguous_delays(self):
        with patch('drive_downloader.request_pacing.time.time', return_value=0):
            self.assertEqual(retry_after_delay('Thu, 01 Jan 1970 00:01:00 GMT'), 60)
        self.assertEqual(retry_after_delay('003'), 3)
        for raw in ('-10', 'inf', '2.5', '4, 6', '９', ''):
            with self.subTest(raw=raw):
                self.assertIsNone(retry_after_delay(raw))

    def test_active_entries_are_never_evicted_and_waits_have_a_deadline(self):
        pacer = HostPacer(interval=1, wait_limit=0.15, max_hosts=2,
                          clock=self.clock.monotonic, sleep=self.clock.sleep)
        pacer.wait('first.example')
        pacer.wait('second.example')
        with self.assertRaisesRegex(requests.Timeout, 'capacity'):
            pacer.wait('third.example')
        with self.assertRaisesRegex(requests.Timeout, 'expired'):
            pacer.wait('first.example')
        self.assertEqual(self.clock.now, 0.15)
        self.clock.sleep(1)
        pacer.wait('third.example')
        pacer.wait('fourth.example')

    def test_drive_and_pinned_clients_share_redirect_budget_in_same_process(self):
        session = Mock()
        first = Mock(status_code=302, headers={'Location': 'https://drive.usercontent.google.com/file'})
        second = Mock(status_code=200, headers={})
        starts = []

        def get(url, **_kwargs):
            starts.append((url.split('/')[2], self.clock.now))
            return first if len(starts) == 1 else second

        session.get.side_effect = get
        drive = Provider(session_factory=lambda: session)
        wait_for_http_host('drive.usercontent.google.com')
        result = drive._get('https://drive.google.com/uc?id=safe', download=True)
        self.assertIs(result, second)
        first.close.assert_called_once()
        self.assertEqual(starts, [('drive.google.com', 0), ('drive.usercontent.google.com', 0.1)])

    @unittest.skipUnless(os.name == 'posix', 'supervised workers use POSIX pipes')
    def test_worker_pacer_shares_budget_with_parent_and_other_workers(self):
        script = """
from unittest.mock import Mock, patch
from drive_downloader.http_transport import PinnedHTTPClient
from tests.test_http_transport import answer, raw_response
connection = Mock()
connection.getresponse.side_effect = [
    raw_response(status=302, headers={'Location': 'https://files.example/content'}),
    raw_response(b'granted'),
]
with patch('drive_downloader.http_transport._PinnedConnection', return_value=connection):
    client = PinnedHTTPClient(resolver=Mock(return_value=[answer('8.8.8.8')]))
    with client.open('https://start.example/file') as response:
        print(b''.join(response.iter_content()).decode())
"""
        wait_for_http_host('files.example')
        for elapsed in (0.1, 0.2):
            self.assertEqual(run_worker([sys.executable, '-B', '-c', script], b'', pace_http=True), b'granted\n')
            self.assertEqual(self.clock.now, elapsed)
        wait_for_http_host('files.example')
        self.assertAlmostEqual(self.clock.now, 0.3)

    @unittest.skipUnless(os.name == 'posix', 'supervised workers use POSIX pipes')
    def test_worker_protocol_rejects_non_hostname_frame(self):
        script = ("import os\n"
                  "fd = int(os.environ['_DLA_REQUEST_PACING_WRITE'])\n"
                  "os.write(fd, b'https://invalid.example/?secret=fixture\\n')\n")
        with self.assertRaisesRegex(WorkerError, '^invalid_pacing_frame$'):
            run_worker([sys.executable, '-B', '-c', script], b'', pace_http=True)
        self.assertEqual(self.pacer._next, {})

    @unittest.skipUnless(os.name == 'posix', 'supervised workers use POSIX pipes')
    def test_supervisor_cancellation_interrupts_a_pending_worker_permit(self):
        cancel = Event()
        script = ("from drive_downloader.request_pacing import wait_for_http_host\n"
                  "wait_for_http_host('files.example')\n")

        def blocked(host, check):
            self.assertEqual(host, 'files.example')
            cancel.set()
            check()

        with patch.object(self.pacer, 'wait', side_effect=blocked):
            with self.assertRaisesRegex(WorkerError, '^cancelled$'):
                run_worker([sys.executable, '-B', '-c', script], b'', pace_http=True, cancel_event=cancel)

    @unittest.skipUnless(os.name == 'posix', 'supervised workers use POSIX pipes')
    def test_child_cooldown_applies_in_parent_and_survives_to_next_worker(self):
        reporter = ("from drive_downloader.request_pacing import observe_http_retry\n"
                    "observe_http_retry('files.example', 503, '20')\n")
        run_worker([sys.executable, '-B', '-c', reporter], b'', pace_http=True)
        with self.assertRaises(HTTPHostDeferred) as parent_error:
            wait_for_http_host('files.example')
        self.assertEqual(parent_error.exception.retry_after, 20)
        consumer = ("from drive_downloader.request_pacing import wait_for_http_host\n"
                    "wait_for_http_host('files.example')\n")
        with self.assertRaises(HTTPHostDeferred) as worker_error:
            run_worker([sys.executable, '-B', '-c', consumer], b'', pace_http=True)
        self.assertEqual(worker_error.exception.retry_after, 20)
        wait_for_http_host('healthy.example')
        self.assertEqual(self.clock.now, 0)


if __name__ == '__main__':
    unittest.main()
