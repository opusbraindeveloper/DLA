"""Media metadata and byte fixtures behind DLA's real local API."""
from base64 import b64decode
from hashlib import sha256
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import sys
import tempfile
import threading
import time
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from drive_downloader.engine import Engine
from drive_downloader.http_transport import PinnedHTTPClient, validate_url
from drive_downloader.media_catalog import MediaItem
from drive_downloader.media_discovery import MediaDiscoveryError
from drive_downloader.media_reference import DirectMediaReference
from drive_downloader.media_service import MediaBackend
from drive_downloader.providers import ProviderRegistry
from drive_downloader.server import LocalServer


PAGE = 'https://youtu.be/visual-test'
SLOW_PAGE = 'https://youtu.be/slow'
THUMBNAIL = 'https://media.example/thumbnail.png'
MEDIA = 'https://media.example/video.mp4'
TITLE = 'Vídeo <img src=x onerror="window.MEDIA_XSS=1">'
PNG = b64decode('iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+aN7cAAAAASUVORK5CYII=')
VIDEO = b'owned browser fixture video payload'


class MediaOrigin(BaseHTTPRequestHandler):
    def do_GET(self):
        mime, body = {'/thumbnail.png': ('image/png', PNG), '/video.mp4': ('video/mp4', VIDEO)}[self.path]
        self.send_response(200)
        self.send_header('Content-Type', mime)
        self.send_header('Content-Length', str(len(body)))
        self.send_header('ETag', '"test-media"')
        self.end_headers()
        self.wfile.write(body)


class MediaFiles:
    validate_url = staticmethod(validate_url)

    def __init__(self, port):
        self.origin = f'http://127.0.0.1:{port}'
        self.transport = PinnedHTTPClient(allow_private=True, allowed_ports=(port,))

    def open(self, url, *, headers=None):
        resource = {THUMBNAIL: '/thumbnail.png', MEDIA: '/video.mp4'}[url]
        reply = self.transport.open(self.origin + resource, headers=headers)
        reply.url = url
        return reply


def catalog():
    return MediaItem.from_extractor({
        'extractor_key': 'Generic', 'id': 'visual-test', 'title': TITLE, 'thumbnail': THUMBNAIL,
        'formats': [
            {'format_id': 'vp9', 'height': 720, 'ext': 'webm', 'protocol': 'https',
             'vcodec': 'vp9', 'acodec': 'opus'},
            {'format_id': 'avc720', 'height': 720, 'ext': 'mp4', 'protocol': 'https',
             'vcodec': 'avc1', 'acodec': 'aac', 'filesize': len(VIDEO)},
            {'format_id': 'avc360', 'height': 360, 'ext': 'mp4', 'protocol': 'https',
             'vcodec': 'avc1', 'acodec': 'aac'},
            {'format_id': 'restricted', 'height': 1080, 'ext': 'mp4', 'protocol': 'https',
             'vcodec': 'avc1', 'acodec': 'aac', 'has_drm': True},
        ],
    })


def main():
    with tempfile.TemporaryDirectory() as directory, ThreadingHTTPServer(
            ('127.0.0.1', 0), MediaOrigin) as origin:
        root = Path(directory)
        destination = root / 'downloads'
        destination.mkdir()
        item = catalog()
        engine = Engine(root / 'tasks.db', ProviderRegistry(http_client=MediaFiles(origin.server_port)),
                        media_backend=MediaBackend(Path('/trusted/fixture.whl')), notifications=False)
        server = LocalServer(0, engine, 'media-browser-fixture-token')
        worker = threading.Thread(target=server.serve_forever, daemon=True)
        worker.start()
        origin_worker = threading.Thread(target=origin.serve_forever, daemon=True)
        origin_worker.start()

        def discover(source, **options):
            if source == SLOW_PAGE:
                while not options['cancel_event'].is_set():
                    time.sleep(.025)
                raise MediaDiscoveryError('media_worker_cancelled')
            assert source == PAGE
            return item

        def resolve(source, selection, **options):
            assert source == PAGE and selection.format_ids == ('avc720',)
            return DirectMediaReference(item, selection, MEDIA)

        try:
            with patch('drive_downloader.media_service.discover', discover), \
                 patch('drive_downloader.media_provider.resolve_direct', resolve):
                engine.start()
                print(json.dumps({'origin': server.expected_origin, 'token': server.token,
                                  'base': str(root), 'destination': str(destination), 'page': PAGE,
                                  'slowPage': SLOW_PAGE, 'title': TITLE, 'sha256': sha256(VIDEO).hexdigest()}),
                      flush=True)
                while not (root / 'stop').exists():
                    time.sleep(.05)
        finally:
            engine.media.cancel()
            server.shutdown()
            server.server_close()
            worker.join(3)
            engine.close()
            origin.shutdown()
            origin_worker.join(3)


if __name__ == '__main__':
    main()
