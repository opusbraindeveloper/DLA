import socket
from concurrent.futures import ThreadPoolExecutor
from functools import partial
from threading import Event
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from requests import Session

from drive_downloader.drive_requests import _DriveHTTPSConnection, new_drive_session
from drive_downloader.google_drive_api import GoogleDriveAPI
from drive_downloader.http_transport import HTTPResolutionTimeout, resolve_tcp
from drive_downloader.provider import Provider
from drive_downloader.request_pacing import request_cancellation_check


def answer(host, port):
    return (socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, '', (host, port))


class DriveRequestsTests(unittest.TestCase):
    def test_both_default_drive_paths_return_the_typed_dns_timeout(self):
        public = Provider()
        public._session().trust_env = False
        metadata = GoogleDriveAPI('X' * 32)
        release = Event()

        def stalled(host, port, **options):
            if not release.wait(5):
                raise AssertionError('DNS fixture was not released')
            return [answer('8.8.8.8', port)]

        with (patch('drive_downloader.http_transport.socket.getaddrinfo', side_effect=stalled),
              patch('drive_downloader.drive_requests.resolve_tcp', partial(resolve_tcp, timeout=0.10)),
              patch('drive_downloader.drive_requests.socket.socket') as connect):
            try:
                for operation in (
                    lambda: public._get('https://drive.google.com/uc?resourcekey=PRIVATE', download=True),
                    lambda: metadata._metadata('folder12345', 'PRIVATE', {}),
                ):
                    with self.assertRaises(HTTPResolutionTimeout) as caught:
                        operation()
                    self.assertEqual(caught.exception.diagnostic.code, 'transfer_http_dns_timeout')
                    self.assertNotIn('PRIVATE', str(caught.exception))
                    self.assertNotIn('X' * 32, str(caught.exception))
            finally:
                release.set()
            connect.assert_not_called()

    def test_pause_during_proxy_lookup_abandons_the_connection(self):
        class Paused(Exception):
            pass

        entered, release, paused = Event(), Event(), Event()

        def stalled(host, port, **options):
            self.assertEqual((host, port), ('proxy.test', 3128))
            entered.set()
            if not release.wait(5):
                raise AssertionError('DNS fixture was not released')
            return [answer('192.0.2.10', port)]

        def check():
            if paused.is_set():
                raise Paused

        def get():
            with new_drive_session() as session, request_cancellation_check(check):
                session.trust_env = False
                session.get('https://drive.google.com/uc',
                            proxies={'https': 'http://proxy.test:3128'})

        with (patch('drive_downloader.http_transport.socket.getaddrinfo', side_effect=stalled),
              patch('drive_downloader.drive_requests.socket.socket') as connect,
              ThreadPoolExecutor(max_workers=1) as callers):
            pending = callers.submit(get)
            try:
                self.assertTrue(entered.wait(2))
                paused.set()
                with self.assertRaises(Paused):
                    pending.result(timeout=1)
            finally:
                release.set()
            connect.assert_not_called()

    def test_connection_tries_resolved_addresses_with_tls_hostname_and_socket_options(self):
        host = 'drive.google.com'
        connection = _DriveHTTPSConnection(host, port=443, timeout=10,
                                           source_address=('192.0.2.99', 0))
        first, second, wrapped = Mock(), Mock(), Mock()
        first.connect.side_effect = OSError()
        answers = [answer('192.0.2.10', 443), answer('192.0.2.20', 443)]
        with (patch('drive_downloader.drive_requests.resolve_tcp', return_value=answers) as resolver,
              patch('drive_downloader.drive_requests.socket.socket', side_effect=[first, second]),
              patch('urllib3.connection._ssl_wrap_socket_and_match_hostname',
                    return_value=SimpleNamespace(socket=wrapped, is_verified=True)) as tls):
            connection.connect()
        resolver.assert_called_once_with(host, 443)
        first.connect.assert_called_once_with(('192.0.2.10', 443))
        first.close.assert_called_once()
        second.connect.assert_called_once_with(('192.0.2.20', 443))
        second.setsockopt.assert_called_once_with(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        second.settimeout.assert_called_once_with(10)
        second.bind.assert_called_once_with(('192.0.2.99', 0))
        self.assertEqual(tls.call_args.kwargs['server_hostname'], host)
        self.assertIs(tls.call_args.kwargs['sock'], second)
        self.assertIs(connection.sock, wrapped)

    def test_drive_adapter_does_not_modify_other_requests_sessions(self):
        with new_drive_session() as drive, Session() as plain:
            drive_manager = drive.get_adapter('https://drive.google.com').poolmanager
            plain_manager = plain.get_adapter('https://drive.google.com').poolmanager
            self.assertIs(drive_manager.connection_from_url('https://drive.google.com').ConnectionCls,
                          _DriveHTTPSConnection)
            self.assertIsNot(plain_manager.connection_from_url('https://drive.google.com').ConnectionCls,
                             _DriveHTTPSConnection)
