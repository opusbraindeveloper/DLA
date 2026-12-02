"""Authenticated, loopback-only desktop bridge. No general filesystem API."""
from __future__ import annotations

import hmac
from contextlib import closing, contextmanager
import json
import mimetypes
import os
from pathlib import Path
import secrets
import shutil
import socket
import subprocess
import sys
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlsplit
from . import __version__
from .reports import batch_lines, batch_spool, support_summary
from .report_download import (ATTACHMENT, CONTENT_TYPE, SUPPORT_ATTACHMENT, SUPPORT_CONTENT_TYPE,
                              SUPPORT_REPORT, ReportDownloads, report_cookie, report_headers, report_ticket)
from .errors import AppError, error_payload
from .plans import SCHEMA_VERSION
from .youtube_source import video_id
from .media_drafts import YOUTUBE_PREVIEW_ID

MAX_BODY = 16384
CSP = "default-src 'none'; script-src 'self'; style-src 'self'; img-src 'self' data:; connect-src 'self'; base-uri 'none'; frame-ancestors 'none'; form-action 'none'"
CLIENT_SOCKET_ERRORS = (BrokenPipeError, ConnectionResetError, ConnectionAbortedError)


class _ClientDisconnected(Exception):
    """The browser closed this request's socket."""


@contextmanager
def _client_io():
    try:
        yield
    except CLIENT_SOCKET_ERRORS:
        raise _ClientDisconnected from None


def token_file(data_dir: Path) -> Path:
    return data_dir / 'app-token'


def write_token(data_dir: Path) -> str:
    data_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    if data_dir.is_symlink():
        raise AppError('data_directory_symlink')
    token = secrets.token_urlsafe(32)
    # O_NOFOLLOW protects the credential from a pre-existing symlink.
    fd = os.open(token_file(data_dir), os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, 'w') as stream:
        os.fchmod(stream.fileno(), 0o600)
        stream.write(token + '\n')
    return token


def read_token(data_dir: Path) -> str:
    fd = os.open(token_file(data_dir), os.O_RDONLY | os.O_NOFOLLOW)
    with os.fdopen(fd) as stream:
        if os.fstat(stream.fileno()).st_mode & 0o077:
            raise AppError('file_access_permissions')
        return stream.read(128).strip()


def pick_directory(initial: str = '') -> dict:
    command = ['zenity', '--file-selection', '--directory', '--title=Carpeta de descarga']
    if initial:
        path = Path(initial).expanduser()
        if not path.is_dir():
            raise AppError('initial_directory_missing')
        command.append('--filename=' + str(path.resolve()) + '/')
    result = subprocess.run(command, capture_output=True, text=True, timeout=300, check=False)
    if result.returncode == 1:
        return {'path': None, 'cancelled': True}
    if result.returncode != 0:
        raise AppError('directory_picker_unavailable')
    path = Path(result.stdout.strip())
    if not path.is_absolute() or not path.is_dir():
        raise AppError('directory_picker_invalid')
    return {'path': str(path.resolve()), 'cancelled': False}


def open_destination(job: dict) -> dict:
    path = Path(job['destination'])
    if not path.is_absolute() or not path.is_dir():
        raise AppError('destination_missing')
    if os.name == 'nt' or sys.platform == 'darwin':
        from .storage import SafeRoot

        with SafeRoot(path, (job['device'], job['inode'])):
            if os.name == 'nt':
                os.startfile(path)
            else:
                subprocess.Popen(['/usr/bin/open', '-b', 'com.apple.finder', str(path)],
                                 stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                 stderr=subprocess.DEVNULL, start_new_session=True)
        return {'opened': True}
    executable = shutil.which('nemo') or shutil.which('xdg-open')
    if not executable:
        raise AppError('folder_opener_unavailable')
    # An absolute path cannot be interpreted as a command option.
    subprocess.Popen([executable, str(path)], stdin=subprocess.DEVNULL,
                     stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                     start_new_session=True)
    return {'opened': True}


def youtube_video_url(source):
    if isinstance(source, str):
        try:
            candidate = source.strip()
            if any(character.isspace() for character in candidate):
                raise ValueError
            key = video_id(candidate)
        except ValueError:
            key = None
        if key:
            return f'https://www.youtube.com/watch?v={key}'
    raise AppError('youtube_video_required')


class LocalServer(ThreadingHTTPServer):
    allow_reuse_address = True
    daemon_threads = True

    def __init__(self, port: int, engine, token: str, static_dir: Path | None = None, *, gallery_renderer=None, youtube_only=False):
        self.engine = engine
        self.token = token
        self.gallery_renderer = gallery_renderer
        self.youtube_only = youtube_only
        self.report_downloads = ReportDownloads()
        self._folder_picker = None
        if os.name == 'nt':
            from .windows_picker import WindowsFolderPicker

            self._folder_picker = WindowsFolderPicker()
        elif sys.platform == 'darwin':
            from .macos_picker import MacOSFolderPicker

            self._folder_picker = MacOSFolderPicker()
        self.static_dir = static_dir or Path(__file__).with_name('static')
        super().__init__(('127.0.0.1', port), Handler)
        self.expected_host = f'127.0.0.1:{self.server_port}'
        self.expected_origin = 'http://' + self.expected_host

    def server_bind(self):
        if os.name == 'nt':
            self.allow_reuse_address = False
            self.socket.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        super().server_bind()

    def select_directory(self, initial):
        if self._folder_picker is None:
            return pick_directory(initial)
        return self._folder_picker.pick(initial)

    def server_close(self):
        try:
            if self._folder_picker is not None:
                self._folder_picker.close()
        finally:
            super().server_close()


class Handler(BaseHTTPRequestHandler):
    server: LocalServer
    protocol_version = 'HTTP/1.1'

    def setup(self):
        super().setup()
        self.connection.settimeout(15)

    def handle_one_request(self):
        try:
            super().handle_one_request()
        except (_ClientDisconnected, *CLIENT_SOCKET_ERRORS):
            self.close_connection = True

    def log_message(self, *_):
        # Never log credentials, query parameters or local filesystem names.
        pass

    def send(self, status: int, payload, content_type='application/json; charset=utf-8', *, cookie=None,
             attachment=None):
        body = json.dumps(payload, ensure_ascii=False).encode() if not isinstance(payload, bytes) else payload
        self.send_response(status)
        self.send_header('Content-Type', content_type)
        self.send_header('Content-Length', str(len(body)))
        self.send_header('Cache-Control', 'no-store')
        self.send_header('Content-Security-Policy', CSP)
        self.send_header('X-Content-Type-Options', 'nosniff')
        self.send_header('Referrer-Policy', 'no-referrer')
        self.send_header('Cross-Origin-Resource-Policy', 'same-origin')
        if cookie is not None:
            self.send_header('Set-Cookie', cookie)
        if attachment is not None:
            self.send_header('Content-Disposition', attachment)
        with _client_io():
            self.end_headers()
            if self.command != 'HEAD':
                self.wfile.write(body)

    def fail(self, status, code):
        self.send(status, error_payload(AppError(code)))

    def issue_report_download(self, report):
        issued = self.server.report_downloads.issue(report)
        if issued is None:
            self.fail(503, 'report_download_busy')
            return
        path, cookie = issued
        self.send(201, {'path': path}, cookie=cookie)

    def guard(self, api: bool) -> bool:
        hosts = self.headers.get_all('Host', [])
        if hosts != [self.server.expected_host]:
            self.fail(403, 'host_forbidden')
            return False
        origins = self.headers.get_all('Origin', [])
        if origins and origins != [self.server.expected_origin]:
            self.fail(403, 'origin_forbidden')
            return False
        sites = self.headers.get_all('Sec-Fetch-Site', [])
        if len(sites) > 1 or any(site not in ('same-origin', 'none') for site in sites):
            self.fail(403, 'external_request_forbidden')
            return False
        if api:
            tokens = self.headers.get_all('X-App-Token', [])
            if len(tokens) != 1 or not hmac.compare_digest(tokens[0].encode('utf-8'), self.server.token.encode('utf-8')):
                self.fail(401, 'auth_required')
                return False
        return True

    def do_OPTIONS(self):
        self.fail(405, 'method_not_allowed')

    def do_HEAD(self):
        self.do_GET()

    def do_GET(self):
        target = urlsplit(self.path)
        if target.scheme or target.netloc:
            self.fail(403, 'destination_forbidden')
            return
        api = target.path.startswith('/api/')
        if not self.guard(api):
            return
        try:
            if api:
                self.api_get(target.path, parse_qs(target.query))
            elif target.path.startswith('/exports/'):
                ticket = report_ticket(target.path)
                if not ticket or self.path != target.path or self.command != 'GET':
                    self.fail(404, 'not_found')
                    return
                cookie = report_cookie(self.headers.get_all('Cookie', []))
                support = report_headers(target.path)[0] == SUPPORT_CONTENT_TYPE
                report = self.server.report_downloads.take(ticket, cookie, support=support)
                if report is None:
                    self.fail(404, 'not_found')
                    return
                if report is SUPPORT_REPORT:
                    self.send(200, support_summary(self.server.engine.db.path),
                              SUPPORT_CONTENT_TYPE + '; charset=utf-8', attachment=SUPPORT_ATTACHMENT)
                else:
                    self.stream_batch(report)
            else:
                # Explicit assets only: no traversal, arbitrary file reads or directory listing.
                allowed = {'/': 'index.html', '/index.html': 'index.html', '/app.js': 'app.js', '/styles.css': 'styles.css', '/style.css': 'style.css', '/static/app.js': 'app.js', '/static/style.css': 'style.css', '/static/storefront.css': 'storefront.css', '/static/brand.svg': 'brand.svg', '/static/i18n.js': 'i18n.js', '/i18n.js': 'i18n.js', '/media.js': 'media.js', '/static/media.js': 'media.js'}
                filename = allowed.get(target.path)
                if filename is None:
                    self.fail(404, 'not_found')
                    return
                path = self.server.static_dir / filename
                body = path.read_bytes()
                if filename == 'index.html' and self.server.youtube_only:
                    body = body.replace(b'<html lang="en">', b'<html lang="en" class="youtube-release">', 1)
                kind = mimetypes.guess_type(filename)[0] or 'application/octet-stream'
                self.send(200, body, kind + '; charset=utf-8')
        except _ClientDisconnected:
            raise
        except FileNotFoundError:
            self.fail(404, 'not_found')
        except (ValueError, TypeError) as exc:
            self.send(400, error_payload(exc))
        except Exception:
            self.fail(500, 'operation_failed')

    def api_get(self, path, query):
        if path == '/api/health':
            self.send(200, {'ok': True, 'version': __version__})
        elif path == '/api/jobs':
            self.send(200, self.server.engine.jobs())
        elif path == '/api/batches':
            self.send(200, self.server.engine.list_batches())
        elif path == '/api/preferences':
            self.send(200, self.server.engine.preferences())
        elif path == '/api/support':
            self.send(200, support_summary(self.server.engine.db.path))
        elif path == '/api/media/capabilities':
            self.send(200, self.server.engine.media.capabilities())
        elif path == '/api/media/drafts':
            self.send(200, self.server.engine.media.list())
        elif path == '/api/source':
            self.send(200, self.server.engine.match_source(query.get('source', [''])[0][:2000]))
        elif path == '/api/disk':
            selected = query.get('path', [''])[0]
            if not selected or not Path(selected).is_absolute() or not Path(selected).is_dir():
                raise AppError('destination_existing_required')
            usage = shutil.disk_usage(selected)
            self.send(200, {'free': usage.free, 'total': usage.total})
        else:
            parts = path.strip('/').split('/')
            if len(parts) == 5 and parts[:3] == ['api', 'media', 'drafts'] and parts[4] == 'thumbnail':
                from .source_review import source_thumbnail

                url = self.server.engine.media.thumbnail(parts[3])
                self.send(200, {'image': source_thumbnail(self.server.engine.provider.http_client, url)})
                return
            if len(parts) == 4 and parts[:3] == ['api', 'media', 'drafts']:
                self.send(200, self.server.engine.media.get(parts[3]))
                return
            if len(parts) == 4 and parts[:2] == ['api', 'jobs'] and parts[3] in ('tree', 'selection'):
                if parts[3] == 'selection':
                    self.send(200, self.server.engine.get_selection(parts[2]))
                else:
                    self.send(200, self.server.engine.browse_tree(parts[2],
                        folder=query.get('folder', [''])[0], offset=int(query.get('offset', ['0'])[0]),
                        limit=int(query.get('limit', ['100'])[0]), search=query.get('search', [''])[0],
                        extension=query.get('extension', [''])[0], sort=query.get('sort', ['name'])[0]))
                return
            if len(parts) in (3, 4) and parts[:2] == ['api', 'batches']:
                if len(parts) == 3:
                    self.send(200, self.server.engine.get_batch(parts[2]))
                elif parts[3] == 'report':
                    self.send(200, self.server.engine.batch_report(parts[2]))
                elif parts[3] == 'export':
                    self.stream_batch(parts[2])
                else:
                    self.fail(404, 'not_found')
                return
            if len(parts) == 4 and parts[:2] == ['api', 'jobs'] and parts[3] == 'plan':
                version = query.get('schema_version', [str(SCHEMA_VERSION)])
                if version not in (['2'], [str(SCHEMA_VERSION)]):
                    raise AppError('plan_version_invalid')
                plan = self.server.engine.download_plan(parts[2])
                self.send(200, plan.to_dict(schema_version=int(version[0])))
                return
            if len(parts) != 4 or parts[:2] != ['api', 'jobs'] or parts[3] != 'files':
                self.fail(404, 'not_found')
                return
            offset = int(query.get('offset', ['0'])[0])
            limit = int(query.get('limit', ['100'])[0])
            if offset < 0 or not 1 <= limit <= 200:
                raise AppError('invalid_pagination')
            self.send(200, self.server.engine.files(parts[2], offset=offset, limit=limit,
                        search=query.get('search', [''])[0][:200], state=query.get('state', [''])[0]))

    def stream_batch(self, batch_id):
        database = self.server.engine.db.path
        if self.command == 'HEAD':
            with closing(batch_lines(database, batch_id)) as lines:
                next(lines)
            self.batch_export_headers()
            return
        with batch_spool(database, batch_id) as source:
            self.batch_export_headers()
            try:
                while chunk := source.read(64 * 1024):
                    self.wfile.write(f'{len(chunk):X}\r\n'.encode() + chunk + b'\r\n')
                self.wfile.write(b'0\r\n\r\n')
            except Exception:
                # Once headers were sent there is no second HTTP response.
                # Missing chunk termination marks the transfer as incomplete.
                self.close_connection = True

    def batch_export_headers(self):
        self.send_response(200)
        self.send_header('Content-Type', CONTENT_TYPE + '; charset=utf-8')
        self.send_header('Content-Disposition', ATTACHMENT)
        self.send_header('Transfer-Encoding', 'chunked')
        self.send_header('Cache-Control', 'no-store')
        self.send_header('Content-Security-Policy', CSP)
        self.send_header('X-Content-Type-Options', 'nosniff')
        self.send_header('Referrer-Policy', 'no-referrer')
        self.send_header('Cross-Origin-Resource-Policy', 'same-origin')
        with _client_io():
            self.end_headers()

    def do_POST(self):
        if not self.guard(True):
            self.close_connection = True
            return
        if self.headers.get('Transfer-Encoding'):
            self.fail(400, 'unsupported_format')
            self.close_connection = True
            return
        try:
            if self.headers.get_content_type() != 'application/json':
                self.fail(415, 'unsupported_media_type')
                self.close_connection = True
                return
            if len(self.headers.get_all('Content-Length', [])) != 1:
                self.fail(400, 'invalid_length')
                self.close_connection = True
                return
            size = int(self.headers.get('Content-Length', '-1'))
            body_limit = 65536 if urlsplit(self.path).path in ('/api/batches', '/api/batches/preview') else MAX_BODY
            if not 0 <= size <= body_limit:
                self.fail(413, 'request_too_large')
                self.close_connection = True
                return
            with _client_io():
                body = self.rfile.read(size)
            data = json.loads(body)
            if not isinstance(data, dict):
                raise AppError('invalid_body')
            target = urlsplit(self.path)
            if target.scheme or target.netloc or target.query:
                raise AppError('invalid_path')
            path = target.path
            if self.server.youtube_only and path in (
                '/api/batches', '/api/batches/preview', '/api/gallery/download', '/api/jobs', '/api/source/thumbnail',
            ):
                raise AppError('youtube_only_release')
            if self.server.youtube_only and path == '/api/source/review':
                if set(data) != {'source'}:
                    raise AppError('invalid_body')
                self.send(200, {'kind': 'media', 'source': youtube_video_url(data['source'])})
            elif path in ('/api/source/review', '/api/source/thumbnail'):
                from .source_review import inspect_source, source_thumbnail

                if set(data) != {'source'}:
                    raise AppError('invalid_body')
                registry = self.server.engine.provider
                if path == '/api/source/review':
                    result = inspect_source(registry, data['source'], renderer=self.server.gallery_renderer)
                    if result['kind'] == 'gallery':
                        source = registry.http_client.validate_url(data['source'].strip())
                        result['review_id'] = self.server.engine.gallery_reviews.remember(source, result)
                    self.send(200, result)
                else:
                    self.send(200, {'image': source_thumbnail(registry.http_client, data['source'])})
            elif path == '/api/media/preview':
                if set(data) != {'source'}:
                    raise AppError('media_invalid')
                source = data['source']
                if self.server.youtube_only:
                    result = self.server.engine.media.preview(youtube_video_url(source), youtube_only=True)
                else:
                    result = self.server.engine.media.preview(source)
                self.send(200, result)
            elif path == '/api/media/cancel':
                if data:
                    raise AppError('media_invalid')
                self.send(200, self.server.engine.media.cancel())
            elif path == '/api/preferences':
                self.send(200, self.server.engine.save_preferences(data))
            elif path == '/api/support/export-ticket':
                if data:
                    raise AppError('invalid_body')
                self.issue_report_download(SUPPORT_REPORT)
            elif path == '/api/batches/preview':
                self.send(200, self.server.engine.preview_batch(data.get('sources')))
            elif path == '/api/batches':
                self.send(201, self.server.engine.create_batch(data.get('sources'), data.get('destination'),
                    concurrency=data.get('concurrency', 4), name=data.get('name')))
            elif path == '/api/gallery/download':
                if set(data) != {'review_id', 'indices', 'destination', 'concurrency', 'name'}:
                    raise AppError('invalid_body')
                self.send(201, self.server.engine.create_gallery(
                    data['review_id'], data['indices'], data['destination'], data['concurrency'], data['name']))
            elif path == '/api/jobs':
                concurrency = data.get('concurrency', 4)
                if type(concurrency) is not int or not 1 <= concurrency <= 8:
                    raise AppError('concurrency_invalid')
                source, destination = data.get('source'), data.get('destination')
                if not isinstance(source, str) or not isinstance(destination, str):
                    raise AppError('source_destination_required')
                name = data.get('name')
                if name is not None and (not isinstance(name, str) or len(name.strip()) > 160):
                    raise AppError('project_name_invalid')
                options = {'name': name} if name else {}
                self.send(201, self.server.engine.create(source, destination, concurrency=concurrency, **options))
            elif path == '/api/pick-directory':
                initial = data.get('path', '')
                if not isinstance(initial, str):
                    raise AppError('destination_invalid')
                self.send(200, self.server.select_directory(initial))
            else:
                parts = path.strip('/').split('/')
                if len(parts) == 5 and parts[:3] == ['api', 'media', 'drafts']:
                    action = parts[4]
                    if self.server.youtube_only and (
                        parts[3] != YOUTUBE_PREVIEW_ID or action not in ('activate', 'selection')
                    ):
                        raise AppError('youtube_only_release')
                    if action == 'dash-video-capability':
                        if set(data) != {'expected_revision'}:
                            raise AppError('media_invalid')
                        self.send(200, self.server.engine.media.dash_video_capability(
                            parts[3], data['expected_revision']))
                        return
                    if action == 'activate':
                        allowed = ({'expected_revision', 'destination'},
                                   {'expected_revision', 'destination',
                                    'dash_activation_token'})
                        if set(data) not in allowed:
                            raise AppError('media_invalid')
                        self.send(200, self.server.engine.activate_media(
                            parts[3], data['expected_revision'],
                            data['destination'],
                            data.get('dash_activation_token')))
                        return
                    expected = {'expected_revision', 'selection'} if action == 'selection' else {'expected_revision'}
                    if action not in ('refresh', 'selection', 'delete'):
                        self.fail(404, 'not_found')
                        return
                    if set(data) != expected:
                        raise AppError('media_invalid')
                    media = self.server.engine.media
                    result = (media.select(parts[3], data['selection'], data['expected_revision']) if action == 'selection' else
                              media.refresh(parts[3], data['expected_revision']) if action == 'refresh' else
                              media.remove(parts[3], data['expected_revision']))
                    self.send(200, result)
                    return
                if len(parts) == 4 and parts[:2] == ['api', 'batches']:
                    if parts[3] == 'export-ticket':
                        if data:
                            raise AppError('invalid_body')
                        batch_id = parts[2]
                        if not self.server.engine.db.rows('SELECT 1 FROM batches WHERE id=?', (batch_id,)):
                            raise AppError('batch_not_found')
                        self.issue_report_download(batch_id)
                        return
                    result = (self.server.engine.retry_batch(parts[2]) if parts[3] == 'retry-creation'
                              else self.server.engine.group_action(parts[2], parts[3]))
                    self.send(200, result)
                    return
                actions = {'start', 'pause', 'resume', 'cancel', 'retry', 'open', 'index', 'verify',
                           'rename', 'priority', 'selection', 'redownload'}
                if len(parts) != 4 or parts[:2] != ['api', 'jobs'] or parts[3] not in actions:
                    self.fail(404, 'not_found')
                    return
                job = next((j for j in self.server.engine.jobs() if str(j['id']) == parts[2]), None)
                if job is None:
                    self.fail(404, 'job_not_found')
                    return
                if parts[3] == 'redownload':
                    if set(data) != {'version'}:
                        raise AppError('invalid_body')
                    self.send(200, self.server.engine.redownload_project(parts[2], data['version']))
                    return
                result = (open_destination(job) if parts[3] == 'open' else
                          self.server.engine.rename(parts[2], data.get('name')) if parts[3] == 'rename' else
                          self.server.engine.set_priority(parts[2], data.get('priority')) if parts[3] == 'priority' else
                          self.server.engine.set_selection(parts[2], data) if parts[3] == 'selection' else
                          self.server.engine.action(parts[2], parts[3]))
                self.send(200, result)
        except _ClientDisconnected:
            raise
        except (ValueError, TypeError, KeyError, json.JSONDecodeError) as exc:
            self.send(400, error_payload(exc))
        except (FileNotFoundError, subprocess.TimeoutExpired, RuntimeError) as exc:
            self.send(400, error_payload(exc))
        except Exception:
            self.fail(500, 'operation_failed')
