"""Run the real DLA HTTP handler and engine over test-process pipes."""
import base64
import hashlib
import http.client
import io
import json
import os
from pathlib import Path
from secrets import token_urlsafe
from types import SimpleNamespace
import sys
from tempfile import TemporaryDirectory

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from drive_downloader.engine import Engine
from drive_downloader.providers import ProviderRegistry
from drive_downloader.server import Handler
from tests.test_engine import PAYLOAD
from tests.test_google_drive_api import response


ORIGIN = 'http://127.0.0.1:19771'
SOURCE = 'https://dla-browser-fixture.invalid/frame.exr'


class DirectSource:
    def validate_url(self, url):
        if url != SOURCE:
            raise ValueError('Unexpected fixture source')
        return url

    def open(self, url, *, headers=None):
        self.validate_url(url)
        reply = response(PAYLOAD, headers={'Content-Type': 'application/octet-stream',
                                           'Content-Length': str(len(PAYLOAD)),
                                           'ETag': '"fixture-source"'})
        reply.url = url
        return reply


class MemoryConnection:
    def __init__(self, incoming):
        self.incoming = incoming
        self.outgoing = io.BytesIO()

    def makefile(self, *_args):
        return io.BytesIO(self.incoming)

    def settimeout(self, _seconds):
        pass

    def sendall(self, data):
        self.outgoing.write(data)


def dispatch(server, request):
    body = base64.b64decode(request['body'], validate=True)
    headers = {name.lower(): value for name, value in request['headers'].items()}
    headers.setdefault('host', server.expected_host)
    headers.update(connection='close')
    if body:
        headers['content-length'] = str(len(body))
    method, target = request['method'], request['target']
    fields = '\r\n'.join(f'{name}: {value}' for name, value in headers.items())
    incoming = f'{method} {target} HTTP/1.1\r\n{fields}\r\n\r\n'.encode('latin-1') + body
    connection = MemoryConnection(incoming)
    Handler(connection, ('127.0.0.1', 0), server)
    parsed = http.client.HTTPResponse(MemoryConnection(connection.outgoing.getvalue()), method=method)
    parsed.begin()
    return {'status': parsed.status, 'headers': dict(parsed.getheaders()),
            'body': base64.b64encode(parsed.read()).decode('ascii')}


def main():
    with TemporaryDirectory(prefix='dla-browser-pipe-') as directory:
        base = Path(directory)
        destination = base / 'downloads'
        destination.mkdir()
        engine = Engine(base / 'tasks.db', ProviderRegistry(http_client=DirectSource()), notifications=False)
        try:
            if os.environ.get('DLA_ENGLISH_DEFAULT_FIXTURE') != '1':
                engine.save_preferences({'locale': 'es'})
            engine.start()
            token = token_urlsafe(24)
            static_dir = Path(__file__).resolve().parents[1] / 'drive_downloader/static'
            server = SimpleNamespace(expected_host=ORIGIN.removeprefix('http://'), expected_origin=ORIGIN,
                                     static_dir=static_dir, engine=engine, token=token, gallery_renderer=None)
            print(json.dumps({'origin': ORIGIN, 'token': token, 'base': directory,
                              'destination': str(destination), 'batchSources': [SOURCE],
                              'payloadHash': hashlib.sha256(PAYLOAD).hexdigest()}), flush=True)
            for line in sys.stdin:
                request = json.loads(line)
                reply = dispatch(server, request)
                print(json.dumps({'id': request['id'], **reply}), flush=True)
        finally:
            engine.close()


if __name__ == '__main__':
    main()
