"""Internal media metadata worker. Run with an isolated interpreter and supervisor.

The pinned wheel is supplied by trusted application configuration, not a URL or
provider field. This process is not an operating-system sandbox.
"""
import argparse
import hashlib
import io
import json
import os
from pathlib import Path
import sys
import tempfile
import zipfile

# Direct script launch under -I still needs this application's own package.
if __package__ in (None, ''):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from drive_downloader.http_transport import HTTPPolicyError
from drive_downloader.media_catalog import MediaCatalogError, MediaItem, MediaSelection
from drive_downloader.media_transport import MediaMetadataTransport
from drive_downloader.media_reference import DirectMediaReference, HLSMediaReference
from drive_downloader.media_dash_reference import DASHMediaReference
from drive_downloader.youtube_source import video_id as youtube_video_id

BACKEND_SHA256 = 'a9e0dd653738374c5d2487fcf215dfe587eb8e9f7af2d680dfd1e88e4125f1b5'
BACKEND_VERSION = '2026.10.26'
BACKEND_BUILD = '2dla'


class BackendError(RuntimeError):
    def __init__(self, code):
        self.code = code
        super().__init__(code)


class BackendHTTPError(BackendError):
    def __init__(self, status, retry_after):
        super().__init__('media_http_failure')
        self.status, self.retry_after = status, retry_after


def extract(url, wheel, *, transport=None, selection=None, format_id=None, delivery='direct'):
    """One single-item extraction. Injected transport is for owned fixtures only."""
    bridge = transport if transport is not None else MediaMetadataTransport()
    url = bridge.client.validate_url(url)
    video_id = youtube_video_id(url)
    if video_id:
        url = f'https://www.youtube.com/watch?v={video_id}'
        if transport is None:
            bridge = MediaMetadataTransport(bridge.client, youtube_id=video_id)
    if 'yt_dlp' in sys.modules:
        raise BackendError('media_worker_requires_fresh_process')
    with Path(wheel).open('rb') as stream:
        archive = stream.read(4 * 1024 * 1024 + 1)
    if len(archive) > 4 * 1024 * 1024 or hashlib.sha256(archive).hexdigest() != BACKEND_SHA256:
        raise BackendError('media_backend_integrity_failed')
    # Import the bytes we verified, not a path another process could replace.
    with tempfile.TemporaryDirectory(prefix='dla-media-backend-') as temporary:
        checked = Path(temporary) / 'backend.whl'
        checked.write_bytes(archive)
        sys.path.insert(0, str(checked))
        os.environ['YTDLP_NO_PLUGINS'] = '1'
        from yt_dlp import YoutubeDL
        from yt_dlp.version import __version__
        from yt_dlp.networking.common import Response
        from yt_dlp.networking.exceptions import HTTPError
        if __version__ != BACKEND_VERSION:
            raise BackendError('media_backend_version_mismatch')
        from yt_dlp.extractor.common import InfoExtractor
        from drive_downloader.media_dash_binding import install_dash_capture, classify_dash_rows
        with zipfile.ZipFile(io.BytesIO(archive)) as source_archive:
            common_source = source_archive.read('yt_dlp/extractor/common.py').decode('utf-8')
        dash_capture = install_dash_capture(InfoExtractor, common_source)
        inside_transport = False
        from drive_downloader.media_hls_metadata import remember_audio_codecs, apply_audio_codecs
        audio_hints = {}; audio_aliases = {}

        def audit(event, values):
            if (event in ('socket.connect', 'socket.getaddrinfo') and not inside_transport
                    or event in ('subprocess.Popen', 'os.system', 'os.posix_spawn')):
                raise BackendError('media_backend_external_operation')
        # Defensive coverage in a disposable worker; this cannot be removed and
        # is not safe to install in the main application process.
        sys.addaudithook(audit)

        class QuietLogger:
            def debug(self, message):
                pass
            warning = error = debug

        class ControlledYDL(YoutubeDL):
            def urlopen(self, request):
                nonlocal inside_transport
                fields = {} if isinstance(request, str) else dict(method=request.method,
                    headers=request.headers, data=request.data, proxies=request.proxies,
                    extensions=request.extensions)
                inside_transport = True
                try:
                    result = bridge.open(request if isinstance(request, str) else request.url, **fields)
                finally:
                    inside_transport = False
                dash_capture.remember_response(request if isinstance(request, str) else request.url,
                                               result.url, result.body, result.status)
                if result.status in (403,410,429,500,502,503,504):
                    from drive_downloader.media_manifest_worker import retry_delay
                    raise BackendHTTPError(result.status,retry_delay(result.headers))
                if result.status == 200:
                    remember_audio_codecs(audio_hints,audio_aliases,result.body,result.url,
                                          request if isinstance(request,str) else request.url)
                response = Response(io.BytesIO(result.body), result.url, result.headers, status=result.status)
                if result.status >= 400:
                    raise HTTPError(response)
                return response

            def build_request_director(self, *args, **kwargs):
                raise BackendError('media_backend_uncontrolled_transport')

        with ControlledYDL({'quiet': True, 'no_warnings': True, 'logger': QuietLogger(),
                            'cachedir': False, 'js_runtimes': {}, 'remote_components': [],
                            'geo_bypass': False, 'allowed_extractors': ['youtube'] if video_id else ['generic', 'html5'],
                            'extractor_args': {'youtube': {'player_skip': ['configs', 'initial_data']}} if video_id else {},
                            # Metadata processing must also accept split-only manifests.
                            # This preference does not select the user's transfer: the
                            # complete catalog and saved IDs are validated below.
                            'skip_download': True, 'format': 'best/bestvideo/bestaudio', 'check_formats': False,
                            'noplaylist': True, 'proxy': '', 'usenetrc': False}) as backend:
            info = backend.extract_info(url, download=False)
        if video_id and info.get('id') != video_id:
            raise BackendError('media_backend_failed')
        apply_audio_codecs(info,audio_hints)
        classify_dash_rows(info)
        reference = {'hls': HLSMediaReference, 'dash': DASHMediaReference}.get(delivery, DirectMediaReference)
        return (MediaItem.from_extractor(info) if selection is None
                else reference.from_extractor(info, selection, format_id))


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--backend-wheel', type=Path, required=True)
    args = parser.parse_args(argv)
    if not sys.flags.isolated:
        parser.error('Media worker requires an isolated interpreter')
    try:
        payload = sys.stdin.buffer.read(65537)
        if len(payload) > 65536:
            raise BackendError('media_worker_input_limit')
        request = json.loads(payload)
        if (not isinstance(request, dict) or set(request) not in ({'schema_version', 'url'}, {'schema_version', 'url', 'selection'}, {'schema_version', 'url', 'selection', 'format_id'}, {'schema_version', 'url', 'selection', 'delivery'}, {'schema_version', 'url', 'selection', 'format_id', 'delivery'})
                or type(request['schema_version']) is not int or request['schema_version'] != 1):
            raise BackendError('media_worker_request_invalid')
        selection = MediaSelection.from_dict(request['selection']) if 'selection' in request else None
        format_id = request.get('format_id')
        if 'format_id' in request and (not isinstance(format_id, str) or format_id not in selection.format_ids):
            raise BackendError('media_worker_request_invalid')
        delivery = request.get('delivery', 'direct')
        if 'delivery' in request and (delivery not in ('hls', 'dash') or selection is None):
            raise BackendError('media_worker_request_invalid')
        item = extract(request['url'], args.backend_wheel, selection=selection, format_id=format_id, delivery=delivery)
        result = ({'ok': True, 'catalog': item.to_dict()} if selection is None else
                  {'ok': True, 'catalog': item.catalog.to_dict(), 'selection': item.selection.to_dict(),
                   'transfer_url': item.url})
        if selection is None and item.thumbnail:
            result['thumbnail'] = item.thumbnail
        if format_id is not None:
            result['format_id'] = format_id
        if delivery in ('hls', 'dash'):
            result['delivery'] = delivery
        if delivery == 'dash':
            result['dash_origins'] = item.private_payload()
    except BackendHTTPError as exc:
        result = {'ok': False, 'code': exc.code, 'status': exc.status, 'retry_after': exc.retry_after}
    except (BackendError, MediaCatalogError) as exc:
        result = {'ok': False, 'code': exc.code}
    except HTTPPolicyError:
        result = {'ok': False, 'code': 'media_network_policy_rejected'}
    except Exception:
        # Backend exceptions can embed page URLs, tokens and response bodies.
        result = {'ok': False, 'code': 'media_extraction_failed'}
    sys.stdout.write(json.dumps(result, ensure_ascii=False, allow_nan=False) + '\n')
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
