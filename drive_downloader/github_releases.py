"""Bounded public GitHub release inventory and stable uploaded-asset transfers.

Only release metadata is read during indexing. Temporary redirect URLs remain
inside the shared transport; persisted identities are canonical sources/IDs.
"""
import hashlib
import json
import math
import re
import threading
import time
from email.utils import parsedate_to_datetime
from urllib.parse import parse_qsl, quote, unquote, urlsplit

from .errors import AppError
from .provider import ProviderError, ProviderTemporaryError


API_ORIGIN = 'https://api.github.com'
API_VERSION = '2026-03-10'
MAX_JSON_BYTES = 2 * 1024 * 1024
MAX_PAGES = 100
MAX_ASSETS = 10000
_OWNER = r'[A-Za-z0-9](?:[A-Za-z0-9-]{0,37}[A-Za-z0-9])?'
_REPO = r'[A-Za-z0-9_.-]{1,100}'
_SOURCE_PATH = re.compile(rf'/({_OWNER})/({_REPO})/releases/(latest|tag/([^/]+))\Z')
_TRANSFER_HEADERS = {'range', 'if-range', 'accept-encoding'}


def _error(code, **params):
    return ProviderError(AppError('provider_github_' + code, **params))


def _forbidden_text(value):
    return any(ord(c) <= 32 or 127 <= ord(c) <= 159 for c in value)


def _valid_metadata_text(value, limit):
    if not isinstance(value, str) or not value.strip():
        return False
    try:
        return (len(value.encode('utf-8')) <= limit
                and not any(ord(c) < 32 or 127 <= ord(c) <= 159 for c in value))
    except UnicodeError:
        return False


def github_release_source(source):
    """Validate and canonicalize an explicit github.com release URL locally."""
    try:
        if (not isinstance(source, str) or not source or len(source) > 4096
                or _forbidden_text(source) or '\\' in source or '?' in source or '#' in source
                or re.search(r'%(?![0-9a-fA-F]{2})', source)):
            raise ValueError
        parsed = urlsplit(source)
        if (parsed.scheme != 'https' or parsed.hostname != 'github.com'
                or parsed.netloc.lower() not in ('github.com', 'github.com:443')
                or parsed.username is not None or parsed.password is not None
                or parsed.port not in (None, 443)):
            raise ValueError
        match = _SOURCE_PATH.fullmatch(parsed.path)
        if not match or match[2] in ('.', '..') or '--' in match[1]:
            raise ValueError
        owner, repo = match[1].lower(), match[2].lower()
        tag = None
        if match[4] is not None:
            tag = unquote(match[4], errors='strict')
            if (not tag or _forbidden_text(tag) or '\\' in tag
                    or any(part in ('', '.', '..') for part in tag.split('/'))):
                raise ValueError
        suffix = 'latest' if tag is None else 'tag/' + quote(tag, safe='')
        canonical = f'https://github.com/{owner}/{repo}/releases/{suffix}'
        return canonical, owner, repo, tag
    except (ValueError, UnicodeError):
        raise _error('source_invalid') from None


def _positive_id(value):
    # GitHub emits JSON integers. Reject bools, floats and textual coercions.
    if type(value) is not int or not 0 < value <= 2**63 - 1:
        raise _error('asset_invalid')
    return str(value)


def _unique_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError('duplicate JSON key')
        result[key] = value
    return result


def _invalid_constant(value):
    raise ValueError('invalid JSON constant')


def _retry_delay(headers):
    now = time.time()
    delays = []
    retry = headers.get('Retry-After')
    if retry is not None:
        try:
            delay = float(retry)
        except (ValueError, TypeError):
            try:
                delay = parsedate_to_datetime(retry).timestamp() - now
            except (ValueError, TypeError, OverflowError):
                delay = None
        if delay is not None and math.isfinite(delay) and delay >= 0:
            delays.append(delay)
    try:
        reset = float(headers.get('X-RateLimit-Reset', '')) - now
        if math.isfinite(reset):
            delays.append(max(0, reset))
    except (ValueError, TypeError, OverflowError):
        pass
    return max(delays) if delays else 3600.0


class GitHubReleaseProvider:
    provider_id = 'github-release'
    # Anonymous GitHub REST quotas are shared by public API identity, not repo.
    retry_scope = hashlib.sha256(API_ORIGIN.encode('ascii')).hexdigest()

    def __init__(self, source, client, metadata_lock=None):
        self.source, self.owner, self.repo, self.tag = github_release_source(source)
        self.identity = hashlib.sha256(self.source.encode('utf-8')).hexdigest()
        self.client = client
        self.metadata_lock = metadata_lock if metadata_lock is not None else threading.Lock()
        self.api_repo = f'{API_ORIGIN}/repos/{self.owner}/{self.repo}'

    def parse(self, source):
        if github_release_source(source)[0] != self.source:
            raise _error('source_mismatch')
        return {'id': self.identity, 'resource_key': None,
                'provider': self.provider_id, 'kind': 'folder'}

    @staticmethod
    def _headers(accept):
        return {'Accept': accept, 'User-Agent': 'DLA',
                'X-GitHub-Api-Version': API_VERSION, 'Accept-Encoding': 'identity'}

    @staticmethod
    def _status(response, allowed):
        status = response.status_code
        if status in (403, 429) or 500 <= status <= 599:
            raise ProviderTemporaryError(
                AppError('provider_github_http_deferred', status=status),
                retry_after=_retry_delay(response.headers))
        if status not in allowed:
            raise _error('http_denied', status=status)

    def _json(self, url):
        response = self.client.open(url, headers=self._headers('application/vnd.github+json'))
        try:
            self._status(response, (200,))
            mime = response.headers.get('Content-Type', '').split(';', 1)[0].strip().lower()
            if (mime not in ('application/json', 'application/vnd.github+json')
                    or response.headers.get('Content-Encoding', 'identity').lower() not in ('', 'identity')):
                raise _error('metadata_invalid')
            length = response.headers.get('Content-Length', '')
            if length and (not re.fullmatch(r'[0-9]{1,19}', length) or int(length) > MAX_JSON_BYTES):
                raise _error('metadata_limit')
            body = bytearray()
            for chunk in response.iter_content(65536):
                if len(body) + len(chunk) > MAX_JSON_BYTES:
                    raise _error('metadata_limit')
                body.extend(chunk)
            try:
                data = json.loads(body.decode('utf-8'), object_pairs_hook=_unique_object,
                                  parse_constant=_invalid_constant)
            except (ValueError, UnicodeError, RecursionError):
                raise _error('metadata_invalid') from None
            return data, response.headers.get('Link')
        finally:
            response.close()

    @staticmethod
    def _next_page(link, endpoint, current_page):
        if link is None:
            return None
        if not isinstance(link, str) or not link or len(link) > 16384:
            raise _error('pagination_invalid')
        next_url = None
        for part in link.split(','):
            match = re.fullmatch(
                r'\s*<([^<>]+)>\s*((?:;\s*[A-Za-z][A-Za-z0-9_-]*\s*=\s*(?:"[^"]*"|[^\s;,"]+)\s*)*)', part)
            if not match:
                raise _error('pagination_invalid')
            parameters = re.findall(r';\s*([A-Za-z][A-Za-z0-9_-]*)\s*=\s*("[^"]*"|[^\s;,"]+)', match[2])
            relations = [value.strip('"').split() for name, value in parameters if name.lower() == 'rel']
            if len(relations) != 1:
                raise _error('pagination_invalid')
            if 'next' not in relations[0]:
                continue
            if next_url is not None:
                raise _error('pagination_invalid')
            url = match[1]
            try:
                parsed = urlsplit(url)
                if (_forbidden_text(url) or '\\' in url or '#' in url
                        or parsed.scheme != 'https' or parsed.netloc != 'api.github.com'
                        or parsed.path != urlsplit(endpoint).path):
                    raise ValueError
                pairs = parse_qsl(parsed.query, strict_parsing=True, max_num_fields=2)
                values = dict(pairs)
                if (len(pairs) != 2 or set(values) != {'per_page', 'page'}
                        or values['per_page'] != '100'
                        or values['page'] != str(current_page + 1)
                        or current_page >= MAX_PAGES):
                    raise ValueError
            except ValueError:
                raise _error('pagination_invalid') from None
            next_url = endpoint + f'?per_page=100&page={current_page + 1}'
        return next_url

    @staticmethod
    def _asset(asset):
        if not isinstance(asset, dict) or not isinstance(asset.get('state'), str):
            raise _error('asset_invalid')
        if asset['state'] != 'uploaded':
            return None
        ident = _positive_id(asset.get('id'))
        name, size = asset.get('name'), asset.get('size')
        if (not _valid_metadata_text(name, 1024) or not name.strip(' .')
                or '/' in name or '\\' in name or name in ('.', '..')
                or type(size) is not int or not 0 <= size <= 2**63 - 1):
            raise _error('asset_invalid')
        digest = asset.get('digest')
        if digest is not None:
            if not isinstance(digest, str) or not re.fullmatch(r'sha256:[0-9a-fA-F]{64}', digest):
                raise _error('digest_invalid')
            digest = digest[7:].lower()
        return {'id': ident, 'name': name, 'kind': 'file', 'size': size,
                'source_sha256': digest, 'md5': None, 'resource_key': None}

    def list_folder(self, folder_id, resource_key=None):
        if folder_id != self.identity or resource_key is not None:
            raise _error('reference_invalid')
        # Serialize complete bounded metadata requests, including body reads.
        # The durable scheduler, rather than this adapter, owns retries.
        with self.metadata_lock:
            suffix = 'latest' if self.tag is None else 'tags/' + quote(self.tag, safe='')
            release, _ = self._json(self.api_repo + '/releases/' + suffix)
            if (not isinstance(release, dict) or type(release.get('id')) is not int
                    or not 0 < release['id'] <= 2**63 - 1
                    or ('draft' in release and type(release['draft']) is not bool)
                    or release.get('draft') is True
                    or not _valid_metadata_text(release.get('tag_name'), 4096)
                    or _forbidden_text(release['tag_name'])):
                raise _error('metadata_invalid')
            name = release.get('name') or release['tag_name']
            if not _valid_metadata_text(name, 4096):
                raise _error('metadata_invalid')
            endpoint = self.api_repo + f'/releases/{release["id"]}/assets'
            url, page, entries, seen = endpoint + '?per_page=100&page=1', 1, [], set()
            while url:
                assets, link = self._json(url)
                if not isinstance(assets, list) or len(assets) > 100:
                    raise _error('metadata_invalid')
                for asset in assets:
                    entry = self._asset(asset)
                    if entry is None:
                        continue
                    if entry['id'] in seen:
                        # Duplicate IDs imply an unstable/malformed pagination snapshot.
                        raise _error('inventory_conflict')
                    seen.add(entry['id'])
                    entries.append(entry)
                    if len(entries) > MAX_ASSETS:
                        raise _error('metadata_limit')
                url = self._next_page(link, endpoint, page)
                page += 1
        return {'name': name, 'complete': True, 'warning': None,
                'warning_diagnostic': None, 'entries': entries}

    def open_file(self, file_id, resource_key=None, headers=None):
        if (not isinstance(file_id, str) or not re.fullmatch(r'[1-9][0-9]{0,18}', file_id)
                or int(file_id) > 2**63 - 1 or resource_key is not None):
            raise _error('reference_invalid')
        request_headers = self._headers('application/octet-stream')
        for name, value in (headers or {}).items():
            if not isinstance(name, str) or name.lower() not in _TRANSFER_HEADERS:
                raise ProviderError(AppError('provider_download_header_forbidden'))
            if name.lower() == 'accept-encoding':
                if value != 'identity':
                    raise ProviderError(AppError('provider_download_header_forbidden'))
                continue
            request_headers[{'range': 'Range', 'if-range': 'If-Range'}[name.lower()]] = value
        # Serialize API request initialization, never the binary stream itself.
        with self.metadata_lock:
            response = self.client.open(self.api_repo + '/releases/assets/' + file_id,
                                        headers=request_headers)
        try:
            self._status(response, (200, 206, 416))
            mime = response.headers.get('Content-Type', '').split(';', 1)[0].strip().lower()
            attachment = response.headers.get('Content-Disposition', '').split(';', 1)[0].strip().lower() == 'attachment'
            if (response.status_code in (200, 206) and not attachment
                    and (mime in ('application/json', 'text/json', 'text/html', 'application/xhtml+xml')
                         or mime.endswith('+json'))):
                raise _error('binary_expected')
            return response
        except BaseException:
            response.close()
            raise
