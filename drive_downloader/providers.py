"""Provider selection preserves Drive while binding direct HTTP sources explicitly."""
import hashlib
import re
import threading
from email.message import Message
from email.utils import collapse_rfc2231_value
from urllib.parse import parse_qsl, urlsplit, urlunsplit, unquote

from .errors import AppError
from .http_transport import HTTPPolicyError, strong_etag

from .provider import (Provider, ProviderError, ProviderTemporaryError, _google_url, _valid_id,
                       _valid_key, metadata_retry_delay)
from .storage import safe_name
from .plans import DownloadItem, DownloadPlan


def _drive_file_info(source):
    """Recognize only explicit public binary-file links, without network access."""
    _google_url(source)
    parsed = urlsplit(source)
    if parsed.hostname != 'drive.google.com':
        raise ProviderError(AppError('provider_google_native_unsupported'))
    if parsed.fragment or re.search(r'%(?![0-9a-fA-F]{2})', parsed.query):
        raise ProviderError(AppError('provider_file_parameters_invalid'))
    try:
        pairs = parse_qsl(parsed.query, keep_blank_values=True, strict_parsing=True,
                          max_num_fields=20, errors='strict')
    except (ValueError, UnicodeError) as error:
        raise ProviderError(AppError('provider_file_parameters_invalid')) from error
    query = {}
    for name, value in pairs:
        if (name in query or not value or any(ord(c) < 32 or ord(c) == 127 for c in name + value)):
            raise ProviderError(AppError('provider_file_parameters_ambiguous'))
        query[name] = value
    match = re.fullmatch(r'/file/d/([A-Za-z0-9_-]+)(?:/(?:view|preview|edit))?/?', parsed.path)
    if match:
        if set(query) - {'resourcekey', 'usp'}:
            raise ProviderError(AppError('provider_file_parameters_unsupported'))
        ident = match[1]
    elif parsed.path == '/uc':
        if set(query) - {'id', 'export', 'resourcekey'} or query.get('export') != 'download' or 'id' not in query:
            raise ProviderError(AppError('provider_download_file_ambiguous'))
        ident = query['id']
    else:
        raise ProviderError(AppError('provider_drive_file_link_unsupported'))
    return {'id': _valid_id(ident), 'resource_key': _valid_key(query.get('resourcekey')),
            'provider': 'google-drive', 'kind': 'file'}


def _download_name(disposition, fallback):
    """Use bounded RFC 2231 metadata, then the common safe local-name policy."""
    if not isinstance(disposition, str) or len(disposition) > 8192:
        return fallback
    message = Message()
    message['Content-Disposition'] = disposition
    try:
        values = [value for name, value in message.get_params(header='Content-Disposition', failobj=[])
                  if name.lower() == 'filename']
        extended = [value for value in values if isinstance(value, tuple)]
        plain = [value for value in values if isinstance(value, str)]
        if len(extended) == 1:
            name = collapse_rfc2231_value(extended[0], errors='strict')
        elif not extended and len(plain) == 1:
            name = plain[0]
        else:
            return fallback
    except (ValueError, LookupError, UnicodeError):
        return fallback
    return safe_name(name) if name.strip(' .') else fallback


class GoogleFileProvider:
    """One public Drive file, using the existing bounded confirmation transport."""
    provider_id = 'google-drive'

    def __init__(self, source, drive):
        self.info = _drive_file_info(source)
        self.drive = drive

    def parse(self, source):
        info = _drive_file_info(source.strip())
        if info != self.info:
            raise ProviderError(AppError('provider_file_source_mismatch'))
        return dict(info)

    def _check_reference(self, file_id, resource_key):
        if file_id != self.info['id'] or resource_key != self.info['resource_key']:
            raise ProviderError(AppError('provider_drive_reference_invalid'))

    def discover(self):
        ident, key = self.info['id'], self.info['resource_key']
        response = self.drive.open_file(ident, key, headers={'Accept-Encoding': 'identity'})
        try:
            if response.status_code == 403:
                body = bytearray()
                for chunk in response.iter_content(8192):
                    body.extend(chunk[:65536 - len(body)])
                    if len(body) == 65536:
                        break
                if re.search(rb'"reason"\s*:\s*"(?:rateLimitExceeded|userRateLimitExceeded|downloadQuotaExceeded)"', body):
                    delay = metadata_retry_delay(response.headers.get('Retry-After', ''))
                    raise ProviderTemporaryError(AppError('provider_index_quota'), retry_after=delay)
            if response.status_code in (429, 500, 502, 503, 504):
                # The durable scheduler owns retries; metadata discovery never loops.
                delay = metadata_retry_delay(response.headers.get('Retry-After', ''))
                raise ProviderTemporaryError(AppError('provider_index_http_deferred', status=response.status_code), retry_after=delay)
            if response.status_code != 200:
                # requests.HTTPError includes the URL, which can contain resource keys.
                raise ProviderError(AppError('provider_drive_file_http', status=response.status_code))
            mime = response.headers.get('Content-Type', '').lower()
            disposition = response.headers.get('Content-Disposition', '')
            if 'text/html' in mime and 'attachment' not in disposition.lower():
                raise ProviderError(AppError('provider_drive_file_html'))
            name = _download_name(disposition, f'Drive-{ident}.bin')
            length = response.headers.get('Content-Length', '')
            size = int(length) if re.fullmatch(r'[0-9]{1,19}', length) else None
            if size is not None and size > 2**63 - 1:
                size = None
            if response.headers.get('Content-Encoding', 'identity').lower() not in ('', 'identity'):
                size = None
        finally:
            # Never buffer the binary body just to learn a name or length.
            response.close()
        access_mode = 'public-resource-key' if key else 'public'
        item = DownloadItem(ident, name, name, size=size, access_mode=access_mode, transfer_mode='direct',
                            transfer_reference={'id': ident, 'resource_key': key})
        return DownloadPlan(self.provider_id, ident, 'file', access_mode, (item,), display_name=name)

    def list_folder(self, folder_id, resource_key=None):
        self._check_reference(folder_id, resource_key)
        plan = self.discover()
        item = plan.items[0]
        return {'name': plan.display_name, 'complete': True, 'warning': None,
                'warning_diagnostic': None,
                'entries': [{'id': item.source_id, 'name': item.display_name, 'kind': 'file',
                             'size': item.size, 'md5': None, 'resource_key': resource_key}]}

    def open_file(self, file_id, resource_key=None, headers=None):
        self._check_reference(file_id, resource_key)
        return self.drive.open_file(file_id, resource_key, headers=headers)


class DirectHTTPProvider:
    provider_id = 'http'
    accept_html = True  # Explicit direct-resource flow preserves the response bytes.
    warning_code = 'provider_http_transfer_warning'

    def __init__(self, source, client):
        self.source = source
        self.client = client
        self.identity = hashlib.sha256(source.encode('utf-8')).hexdigest()
        parsed = urlsplit(source)
        self.admission_host = parsed.hostname
        origin = f'{parsed.scheme}://{parsed.hostname}:{parsed.port or (443 if parsed.scheme == "https" else 80)}'
        self.retry_scope = hashlib.sha256(origin.encode('utf-8')).hexdigest()
        self.name = safe_name(unquote(urlsplit(source).path.rsplit('/', 1)[-1]) or 'download.bin')

    def parse(self, source):
        if self.client.validate_url(source) != self.source:
            raise AppError('provider_http_source_mismatch')
        return {'id': self.identity, 'resource_key': None, 'provider': self.provider_id, 'kind': 'file'}

    def list_folder(self, folder_id, resource_key=None):
        if folder_id != self.identity or resource_key is not None:
            raise AppError('provider_http_inventory_invalid')
        plan = self.discover()
        return {'name': plan.display_name, 'complete': True,
                'warning': plan.warnings[0],
                'warning_diagnostic': AppError(self.warning_code),
                'entries': [{'id': item.source_id, 'name': item.display_name, 'kind': item.kind,
                             'size': item.size, 'md5': None, 'resource_key': None} for item in plan.items]}

    def discover(self):
        return DownloadPlan(self.provider_id, self.identity, 'file', 'link',
                            (DownloadItem(self.identity, self.name, self.name, transfer_reference=self.source,
                                          access_mode='link', transfer_mode='direct'),),
                            display_name=self.name,
                            warnings=(str(AppError(self.warning_code)),))

    def open_file(self, file_id, resource_key=None, headers=None):
        self._check_reference(file_id, resource_key)
        return self.client.open(self.source, headers=headers)

    def _check_reference(self, file_id, resource_key):
        if file_id != self.identity or resource_key is not None:
            raise AppError('provider_transfer_reference_invalid')


_DROPBOX_HOSTS = ('dropbox.com', 'www.dropbox.com')
_DROPBOX_PATH = re.compile(r'/(?:s|scl/fi)/[A-Za-z0-9_-]{1,256}/([^/]+)')
_DROPBOX_CHECKPOINT = re.compile(r'"dla-dropbox:[0-9a-f]{64}:(.*)"')


class DropboxSharedFileProvider(DirectHTTPProvider):
    provider_id = 'dropbox'
    accept_html = False
    unexpected_html_code = 'provider_dropbox_download_restricted'
    warning_code = 'provider_dropbox_transfer_warning'

    def __init__(self, source, client):
        super().__init__(source, client)
        self.download_url = self._download_url(source)
        self.identity = hashlib.sha256(('dropbox-shared-file\0' + self.download_url).encode('utf-8')).hexdigest()

    @staticmethod
    def _download_url(source):
        parsed = urlsplit(source)
        if parsed.path.startswith(('/scl/fo/', '/sh/')):
            raise AppError('provider_dropbox_folders_unsupported')
        match = _DROPBOX_PATH.fullmatch(parsed.path)
        if (parsed.hostname not in _DROPBOX_HOSTS or parsed.scheme != 'https'
                or parsed.port not in (None, 443) or match is None):
            raise AppError('provider_dropbox_link_invalid')
        try:
            name = unquote(match[1], errors='strict')
            if name in ('.', '..') or any(c in '/\\' or ord(c) < 32 or ord(c) == 127 for c in name):
                raise ValueError()
            fields = parse_qsl(parsed.query, keep_blank_values=True, strict_parsing=True,
                               max_num_fields=32, errors='strict')
            if len(fields) != len({key for key, _ in fields}):
                raise ValueError()
            if any(not key or any(ord(c) < 32 or ord(c) == 127 for c in key + value)
                   for key, value in fields):
                raise ValueError()
            for key, value in fields:
                if ((key in ('dl', 'raw') and value not in ('0', '1'))
                        or (key == 'rlkey' and not re.fullmatch(r'[A-Za-z0-9_-]{1,256}', value))):
                    raise ValueError()
        except (ValueError, UnicodeError):
            raise AppError('provider_dropbox_link_invalid') from None
        # Retain existing percent escapes and access fields byte-for-byte.
        query = [raw for (key, _), raw in zip(fields, parsed.query.split('&')) if key not in ('dl', 'raw')]
        query.append('dl=1')
        return urlunsplit(('https', 'www.dropbox.com', parsed.path, '&'.join(query), ''))

    @staticmethod
    def _redirect(url):
        parsed = urlsplit(url)
        if (parsed.scheme != 'https' or parsed.port not in (None, 443)
                or not any(parsed.hostname == domain or parsed.hostname.endswith('.' + domain)
                           for domain in ('dropbox.com', 'dropboxusercontent.com'))):
            raise HTTPPolicyError('Dropbox redirect leaves the allowed domains')

    def open_file(self, file_id, resource_key=None, headers=None):
        self._check_reference(file_id, resource_key)
        outgoing = dict(headers or {})
        if 'Range' in outgoing:
            saved = _DROPBOX_CHECKPOINT.fullmatch(strong_etag(outgoing.pop('If-Range', None)) or '')
            if saved is None:
                # A checkpoint from an older build did not bind the final URI.
                outgoing.pop('Range')
            else:
                outgoing['If-Range'] = f'"{saved[1]}"'
        response = self.client.open(self.download_url, headers=outgoing, redirect_policy=self._redirect)
        if response.status_code in (401, 403):
            response.close()
            raise AppError('provider_dropbox_download_restricted')
        if response.status_code in (404, 410):
            response.close()
            raise AppError('provider_dropbox_file_unavailable')
        if response.status_code in (200, 206):
            wire = strong_etag(response.headers.pop('ETag', None))
            if wire is not None and response.url:
                # Even a strong tag is scoped to the selected resource. Keep
                # only a digest of the final URI, which may contain access keys.
                scope = hashlib.sha256(response.url.encode()).hexdigest()
                checkpoint = strong_etag(f'"dla-dropbox:{scope}:{wire[1:-1]}"')
                if checkpoint is not None:
                    response.headers['ETag'] = checkpoint
        return response


class ProviderRegistry:
    def __init__(self, *, http_client=None, drive=None):
        from .http_transport import PinnedHTTPClient
        self.drive = drive or Provider()
        self.github_metadata_lock = threading.RLock()
        self.http_client = http_client or PinnedHTTPClient()
        self.media_factory = None

    def select(self, source):
        return self._select(source)

    def select_saved(self, source, is_legacy_http):
        return self._select(source, is_legacy_http)

    def _select(self, source, is_legacy_http=None):
        if not isinstance(source, str):
            raise AppError('provider_url_required')
        source = source.strip()
        if source.startswith(('rss+http://', 'rss+https://')):
            from .rss_media import RSSMediaProvider
            return RSSMediaProvider(source, self.http_client)
        if source.startswith('media:'):
            if self.media_factory is None or not re.fullmatch(r'media:[0-9a-f]{32}', source):
                raise AppError('media_invalid')
            return self.media_factory(source)
        parsed = urlsplit(source)
        host = (parsed.hostname or '').lower()
        if host == 'github.com' and re.match(r'^/[^/]+/[^/]+/releases(?:/|$)', parsed.path):
            if not re.match(r'^/[^/]+/[^/]+/releases/(?:download/|latest/download/)', parsed.path):
                from .github_releases import GitHubReleaseProvider
                return GitHubReleaseProvider(source, self.http_client, metadata_lock=self.github_metadata_lock)
        if host == 'docs.google.com' or (host == 'drive.google.com' and
                (parsed.path.startswith('/file/') or parsed.path == '/uc')):
            return GoogleFileProvider(source, self.drive)
        if '://' not in source or host in ('drive.google.com', 'docs.google.com'):
            self.drive.parse(source)
            return self.drive
        # No DNS or connection during recognition; .open validates and pins DNS.
        normalized = self.http_client.validate_url(source)
        direct = DirectHTTPProvider(normalized, self.http_client)
        parsed = urlsplit(normalized)
        if parsed.path.lower().endswith('.rss') and not (is_legacy_http is not None and is_legacy_http(direct.identity)):
            from .rss_media import RSSMediaProvider
            return RSSMediaProvider(normalized, self.http_client)
        if parsed.hostname == 'commons.wikimedia.org':
            from .commons_gallery import CATEGORY_PATH, CommonsGalleryProvider
            if (CATEGORY_PATH.match(parsed.path)
                    and not (is_legacy_http is not None and is_legacy_http(direct.identity))):
                return CommonsGalleryProvider(normalized, self.http_client)
        if (parsed.hostname in _DROPBOX_HOSTS
                and parsed.path.startswith(('/s/', '/scl/fi/', '/scl/fo/', '/sh/'))
                and not (is_legacy_http is not None and is_legacy_http(direct.identity))):
            return DropboxSharedFileProvider(normalized, self.http_client)
        return direct

    def parse(self, source):
        return self.select(source).parse(source.strip())
