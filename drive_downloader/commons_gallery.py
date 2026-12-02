"""Public image originals from one Wikimedia Commons category."""
import hashlib
import json
import re
from urllib.parse import parse_qsl, quote, unquote, urlencode, urlsplit

from .errors import AppError
from .provider import ProviderTemporaryError
from .request_pacing import check_request_cancellation


HOST = 'commons.wikimedia.org'
UPLOAD_HOST = 'upload.wikimedia.org'
API = f'https://{HOST}/w/api.php'
_USER_AGENT = 'DLA/0.3 (DownLoadAnything)'
_ORIGINAL_ATTRIBUTION = {
    ('utm_source', HOST), ('utm_campaign', 'imageinfo'), ('utm_content', 'original'),
}
CATEGORY_PREFIX = '/wiki/Category:'
CATEGORY_PATH = re.compile(r'/wiki/Category(?::|%3[aA])')
PAGE_SIZE = 50
MAX_PAGES = 200
MAX_JSON = 2 * 1024 * 1024
_PAGE_ID = r'[1-9][0-9]{0,14}'
_SHA1 = r'[a-f0-9]{40}'
_ASSET = re.compile(rf'({_PAGE_ID}):({_SHA1})')
_ORIGINAL = re.compile(r'/wikipedia/commons/[0-9a-f]/[0-9a-f]{2}/([^/]+)')


def _plain_text(value, limit):
    return (isinstance(value, str) and bool(value.strip()) and len(value) <= limit
            and all(ord(c) >= 32 and not 127 <= ord(c) <= 159
                    and not 0xD800 <= ord(c) <= 0xDFFF for c in value))


def _unique_object(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError('Repeated metadata field')
    return result


def _no_metadata_redirect(_):
    raise AppError('provider_commons_metadata_invalid')


class CommonsGalleryProvider:
    provider_id = 'wikimedia-commons'
    admission_host = UPLOAD_HOST
    accept_html = False
    unexpected_html_code = 'provider_commons_asset_unavailable'

    def __init__(self, source, client):
        self.client = client
        self.source, self.title = self._source(source)
        self.identity = hashlib.sha256(('commons-gallery\0' + self.source).encode()).hexdigest()

    def _source(self, source):
        url = urlsplit(self.client.validate_url(source))
        category = CATEGORY_PATH.match(url.path)
        if (url.scheme != 'https' or url.netloc not in (HOST, HOST + ':443')
                or url.query or url.fragment or category is None):
            raise AppError('provider_commons_source_invalid')
        try:
            title = unquote(url.path[category.end():], errors='strict').replace('_', ' ').strip()
        except UnicodeError:
            raise AppError('provider_commons_source_invalid') from None
        if not _plain_text(title, 250) or any(c in title for c in '#?\\'):
            raise AppError('provider_commons_source_invalid')
        return f'https://{HOST}{CATEGORY_PREFIX}{quote(title.replace(" ", "_"), safe="")}', title

    def parse(self, source):
        if self._source(source)[0] != self.source:
            raise AppError('provider_commons_source_invalid')
        return {'id': self.identity, 'resource_key': None, 'provider': self.provider_id, 'kind': 'folder'}

    @staticmethod
    def _defer(response):
        retry = response.headers.get('Retry-After', '')
        raise ProviderTemporaryError(AppError('provider_commons_deferred'),
                                     retry_after=max(30, int(retry)) if re.fullmatch(r'[0-9]{1,8}', retry) else 60)

    def _query(self, **params):
        check_request_cancellation()
        url = API + '?' + urlencode({'action': 'query', 'format': 'json', 'formatversion': 2,
                                       'maxlag': 5, **params})
        with self.client.open(url, headers={'Accept': 'application/json', 'Accept-Encoding': 'identity',
                                            'User-Agent': _USER_AGENT},
                              redirect_policy=_no_metadata_redirect) as response:
            if response.status_code == 429 or 500 <= response.status_code <= 599:
                self._defer(response)
            if response.status_code != 200:
                raise AppError('provider_commons_access_denied')
            mime = response.headers.get('Content-Type', '').split(';', 1)[0].lower().strip()
            if mime != 'application/json' or response.headers.get('Content-Encoding', 'identity') != 'identity':
                raise AppError('provider_commons_metadata_invalid')
            body = bytearray()
            for chunk in response.iter_content(65536):
                check_request_cancellation()
                if len(body) + len(chunk) > MAX_JSON:
                    raise AppError('provider_commons_inventory_limit')
                body.extend(chunk)
            try:
                result = json.loads(body.decode(), object_pairs_hook=_unique_object)
            except (ValueError, RecursionError):
                raise AppError('provider_commons_metadata_invalid') from None
            if isinstance(result, dict) and isinstance(result.get('error'), dict):
                if result['error'].get('code') in ('maxlag', 'ratelimited'):
                    self._defer(response)
                raise AppError('provider_commons_access_denied')
            if not isinstance(result, dict) or result.get('warnings') or not isinstance(result.get('query'), dict):
                raise AppError('provider_commons_metadata_invalid')
            return result

    @staticmethod
    def _original_url(url, *, from_metadata=False):
        parsed = urlsplit(url)
        match = _ORIGINAL.fullmatch(parsed.path)
        if (parsed.scheme != 'https' or parsed.netloc != UPLOAD_HOST or parsed.fragment
                or match is None or any(c in unquote(match[1]) for c in '/\\')):
            raise AppError('provider_commons_asset_unavailable')
        if parsed.query:
            if from_metadata:
                # The API decorates originals with campaign attribution.
                try:
                    fields = parse_qsl(parsed.query, strict_parsing=True, max_num_fields=3)
                except ValueError:
                    fields = []
                if set(fields) == _ORIGINAL_ATTRIBUTION:
                    return parsed._replace(query='').geturl()
            raise AppError('provider_commons_asset_unavailable')
        return url

    def _metadata(self, page_ids):
        data = self._query(pageids='|'.join(map(str, page_ids)), prop='imageinfo',
                           iiprop='url|size|mime|sha1', iilimit=1)
        pages = data['query'].get('pages')
        if not isinstance(pages, list) or len(pages) != len(page_ids):
            raise AppError('provider_commons_metadata_invalid')
        if 'continue' in data:
            # The current upload is the first entry. A single file can also
            # report a continuation into older uploads, which we do not use.
            later = data['continue']
            if (len(page_ids) != 1 or not isinstance(later, dict) or set(later) != {'continue', 'iistart'}
                    or not all(_plain_text(value, 128) for value in later.values())):
                raise AppError('provider_commons_metadata_invalid')
        expected, found = set(page_ids), {}
        for page in pages:
            if not isinstance(page, dict):
                raise AppError('provider_commons_metadata_invalid')
            page_id = page.get('pageid')
            if page.get('missing') or page.get('invalid'):
                raise AppError('provider_commons_asset_unavailable')
            if type(page_id) is not int or page_id not in expected or page_id in found or page.get('ns') != 6:
                raise AppError('provider_commons_metadata_invalid')
            title = page.get('title')
            infos = page.get('imageinfo')
            if (not _plain_text(title, 260) or not title.startswith('File:') or not title[5:].strip()
                    or not isinstance(infos, list) or len(infos) != 1 or not isinstance(infos[0], dict)):
                raise AppError('provider_commons_asset_unavailable')
            info = infos[0]
            size, mime, revision, url = (info.get(field) for field in ('size', 'mime', 'sha1', 'url'))
            if (type(size) is not int or not 0 < size < 2**63 or not _plain_text(mime, 100)
                    or not isinstance(revision, str) or re.fullmatch(_SHA1, revision) is None
                    or not isinstance(url, str)):
                raise AppError('provider_commons_metadata_invalid')
            if mime.startswith('image/'):
                url = self._original_url(self.client.validate_url(url), from_metadata=True)
            found[page_id] = (title[5:], size, mime, revision, url)
        return found

    def list_folder(self, folder_id, resource_key=None):
        if folder_id != self.identity or resource_key is not None:
            raise AppError('provider_commons_source_invalid')
        entries, seen, cursors = [], set(), set()
        continuation = {}
        for _ in range(MAX_PAGES):
            data = self._query(list='categorymembers', cmtitle='Category:' + self.title,
                               cmtype='file', cmlimit=PAGE_SIZE, **continuation)
            members = data['query'].get('categorymembers')
            if not isinstance(members, list) or len(members) > PAGE_SIZE:
                raise AppError('provider_commons_metadata_invalid')
            ids = []
            for item in members:
                page_id = item.get('pageid') if isinstance(item, dict) else None
                if (type(page_id) is not int or not re.fullmatch(_PAGE_ID, str(page_id))
                        or page_id in seen or item.get('ns') != 6):
                    raise AppError('provider_commons_metadata_invalid')
                seen.add(page_id)
                ids.append(page_id)
            if ids:
                metadata = self._metadata(ids)
                for page_id in ids:
                    name, size, mime, revision, _ = metadata[page_id]
                    if mime.startswith('image/'):
                        entries.append({'id': f'{page_id}:{revision}', 'name': name, 'kind': 'file', 'size': size})
            if 'continue' not in data:
                return {'complete': True, 'name': self.title, 'entries': entries}
            continuation = data['continue']
            if (not isinstance(continuation, dict) or set(continuation) != {'continue', 'cmcontinue'}
                    or not all(_plain_text(value, 1024) for value in continuation.values())):
                raise AppError('provider_commons_metadata_invalid')
            cursor = continuation['cmcontinue']
            if cursor in cursors:
                raise AppError('provider_commons_metadata_invalid')
            cursors.add(cursor)
        raise AppError('provider_commons_inventory_limit')

    def open_file(self, file_id, resource_key=None, headers=None):
        match = _ASSET.fullmatch(file_id) if isinstance(file_id, str) else None
        if match is None or resource_key is not None:
            raise AppError('provider_transfer_reference_invalid')
        page_id = int(match[1])
        _, _, mime, revision, url = self._metadata([page_id])[page_id]
        if not mime.startswith('image/') or revision != match[2]:
            raise AppError('provider_commons_asset_changed')
        response = self.client.open(url, headers={**(headers or {}), 'User-Agent': _USER_AGENT},
                                    redirect_policy=self._original_url)
        if response.status_code == 429 or 500 <= response.status_code <= 599:
            response.close()
            self._defer(response)
        actual = response.headers.get('Content-Type', '').split(';', 1)[0].strip().lower()
        if ((response.status_code in (200, 206) and actual != mime)
                or response.status_code in (401, 403, 404, 410)):
            response.close()
            raise AppError('provider_commons_asset_unavailable')
        return response

    @staticmethod
    def file_revision_bounds(file_id):
        # The files_source index can match every revision of this page.
        match = _ASSET.fullmatch(file_id) if isinstance(file_id, str) else None
        if match is None:
            raise AppError('provider_transfer_reference_invalid')
        page_id = match[1]
        return f'{page_id}:', f'{page_id};'

    @staticmethod
    def expected_source_sha1(file_id):
        match = _ASSET.fullmatch(file_id) if isinstance(file_id, str) else None
        if match is None:
            raise AppError('provider_transfer_reference_invalid')
        return match[2]
