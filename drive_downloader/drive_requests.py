"""Requests transport for Drive with a cancellable wait for local DNS."""
import socket
import sys

from requests import Session
from requests.adapters import HTTPAdapter
from urllib3 import HTTPSConnectionPool
from urllib3.connection import HTTPSConnection
from urllib3.exceptions import ConnectTimeoutError, NameResolutionError, NewConnectionError
from urllib3.util import Timeout
from urllib3.util.connection import allowed_gai_family

from .http_transport import HTTPResolutionTimeout, resolve_tcp
from .request_pacing import check_request_cancellation


class _DNSWaitExpired(Exception):
    """Carry the typed timeout past urllib3's socket error handling."""

    def __init__(self, timeout):
        self.timeout = timeout
        super().__init__(str(timeout))


class _DriveHTTPSConnection(HTTPSConnection):
    def _new_conn(self):
        host = self._dns_host.strip('[]')
        try:
            answers = resolve_tcp(host, self.port)
        except HTTPResolutionTimeout as error:
            raise _DNSWaitExpired(error) from None
        except socket.gaierror as error:
            raise NameResolutionError(self.host, self, error) from error
        except OSError as error:
            raise NewConnectionError(self, 'Failed to resolve host') from error

        family = allowed_gai_family()
        last_error = None
        for af, socktype, protocol, _, address in answers:
            if family != socket.AF_UNSPEC and af != family:
                continue
            check_request_cancellation()
            sock = None
            try:
                sock = socket.socket(af, socktype, protocol)
                for option in self.socket_options or ():
                    sock.setsockopt(*option)
                if self.timeout is not Timeout.DEFAULT_TIMEOUT:
                    sock.settimeout(self.timeout)
                if self.source_address:
                    sock.bind(self.source_address)
                sock.connect(address)
            except OSError as error:
                if sock is not None:
                    sock.close()
                last_error = error
                continue
            sys.audit('http.client.connect', self, self.host, self.port)
            return sock
        if isinstance(last_error, TimeoutError):
            raise ConnectTimeoutError(self, 'Drive connection timed out') from last_error
        raise NewConnectionError(self, 'Failed to connect to resolved host') from last_error


class _DriveHTTPSConnectionPool(HTTPSConnectionPool):
    ConnectionCls = _DriveHTTPSConnection


class _DriveHTTPAdapter(HTTPAdapter):
    def init_poolmanager(self, *args, **kwargs):
        super().init_poolmanager(*args, **kwargs)
        self.poolmanager.pool_classes_by_scheme = {
            **self.poolmanager.pool_classes_by_scheme, 'https': _DriveHTTPSConnectionPool,
        }

    def proxy_manager_for(self, proxy, **proxy_kwargs):
        if proxy in self.proxy_manager:
            return self.proxy_manager[proxy]
        manager = super().proxy_manager_for(proxy, **proxy_kwargs)
        if not proxy.lower().startswith('socks'):
            manager.pool_classes_by_scheme = {
                **manager.pool_classes_by_scheme, 'https': _DriveHTTPSConnectionPool,
            }
        return manager

    def send(self, *args, **kwargs):
        try:
            return super().send(*args, **kwargs)
        except _DNSWaitExpired as error:
            raise error.timeout from None


def new_drive_session():
    session = Session()
    session.mount('https://', _DriveHTTPAdapter())
    return session
