"""Opt-in Drive v3 metadata for public folders. Bytes use the public writer."""
import json
import os
import re
import stat
import sys

import requests

from .drive_requests import new_drive_session
from .errors import AppError
from .http_transport import HTTPResolutionTimeout
from .provider import (Provider, ProviderError, ProviderTemporaryError, _valid_id, _valid_key,
                       metadata_retry_delay)
from .request_pacing import HTTPHostDeferred, observe_http_retry, wait_for_http_host


_FILES = 'https://www.googleapis.com/drive/v3/files'
_FOLDER = 'application/vnd.google-apps.folder'
_ENTRY_FIELDS = 'id,name,mimeType,resourceKey,size,md5Checksum,sha256Checksum,capabilities(canDownload)'
_KEY = re.compile(r'[A-Za-z0-9_-]{20,128}')
_KEY_FILE_LIMIT = 132
_MAX_BODY = 2 * 1024 * 1024
_MAX_PAGES = 1000
_PAGE_SIZE = 100


def read_drive_api_key(path):
    try:
        if os.name == 'nt':
            from .windows_state import read_private_file

            data = read_private_file(path, _KEY_FILE_LIMIT)
        else:
            descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
            with os.fdopen(descriptor, 'rb') as stream:
                info = os.fstat(descriptor)
                if (not stat.S_ISREG(info.st_mode) or stat.S_IMODE(info.st_mode) != 0o600
                        or info.st_uid != os.getuid() or info.st_size > _KEY_FILE_LIMIT):
                    raise ValueError()
                if sys.platform == 'darwin':
                    from .macos_state import check_private_acl

                    check_private_acl(descriptor, info.st_uid)
                data = stream.read(_KEY_FILE_LIMIT + 1)
        if len(data) > _KEY_FILE_LIMIT:
            raise ValueError()
        key = data.decode('ascii').strip()
        if not _KEY.fullmatch(key):
            raise ValueError()
        return key
    except (OSError, ValueError):
        raise ProviderError(AppError('provider_drive_api_key_file_invalid')) from None


def _invalid():
    return ProviderError(AppError('provider_drive_api_metadata_invalid'))


def _json_body(response, check):
    body = bytearray()
    for chunk in response.iter_content(64 * 1024):
        if check is not None:
            check()
        if len(chunk) + len(body) > _MAX_BODY:
            raise ProviderError(AppError('provider_drive_api_inventory_limit'))
        body.extend(chunk)
    try:
        document = json.loads(body)
    except (ValueError, RecursionError):
        raise _invalid() from None
    if not isinstance(document, dict):
        raise _invalid()
    return document


def _name(value):
    if (not isinstance(value, str) or not value.strip() or len(value) > 4096
            or '\0' in value or any(0xd800 <= ord(char) <= 0xdfff for char in value)):
        raise _invalid()
    return value


def _digest(value, length):
    if value is None:
        return None
    if not isinstance(value, str) or not re.fullmatch(f'[0-9a-fA-F]{{{length}}}', value):
        raise _invalid()
    return value.lower()


def _entry(item):
    if not isinstance(item, dict):
        raise _invalid()
    ident, name = _valid_id(item.get('id')), _name(item.get('name'))
    mime = item.get('mimeType')
    if not isinstance(mime, str) or '/' not in mime or len(mime) > 255:
        raise _invalid()
    capabilities = item.get('capabilities', {})
    if not isinstance(capabilities, dict) or ('canDownload' in capabilities
                                               and type(capabilities['canDownload']) is not bool):
        raise _invalid()
    size = item.get('size')
    if size is not None:
        if not isinstance(size, str) or not re.fullmatch('[0-9]{1,19}', size) or int(size) > 2**63 - 1:
            raise _invalid()
        size = int(size)
    kind, reason = 'file', None
    if mime == _FOLDER:
        kind = 'folder'
    elif mime == 'application/vnd.google-apps.shortcut':
        kind, reason = 'unsupported', AppError('provider_drive_api_shortcut_unsupported')
    elif mime.startswith('application/vnd.google-apps.'):
        kind, reason = 'unsupported', AppError('provider_google_native_unsupported')
    elif capabilities.get('canDownload') is False:
        kind, reason = 'unsupported', AppError('provider_drive_api_download_restricted')
    return {'id': ident, 'name': name, 'kind': kind, 'mime_type': mime,
            'resource_key': _valid_key(item.get('resourceKey')), 'size': size,
            'md5': _digest(item.get('md5Checksum'), 32),
            'source_sha256': _digest(item.get('sha256Checksum'), 64), 'diagnostic': reason}


class GoogleDriveAPI(Provider):
    def __init__(self, api_key, *, metadata_session_factory=new_drive_session, **options):
        super().__init__(**options)
        if not isinstance(api_key, str) or not _KEY.fullmatch(api_key):
            raise ProviderError(AppError('provider_drive_api_key_file_invalid'))
        self._api_key = api_key
        self._metadata_session_factory = metadata_session_factory

    def _metadata(self, file_id, resource_key, params, *, list_files=False, check=None):
        if not hasattr(self._local, 'metadata_session'):
            session = self._metadata_session_factory()
            session.trust_env = False
            self._local.metadata_session = session
        session = self._local.metadata_session
        session.cookies.clear()
        headers = {'X-Goog-Api-Key': self._api_key, 'Accept': 'application/json',
                   'Accept-Encoding': 'identity'}
        if resource_key is not None:
            headers['X-Goog-Drive-Resource-Keys'] = f'{file_id}/{resource_key}'
        url = _FILES if list_files else f'{_FILES}/{file_id}'
        try:
            wait_for_http_host('www.googleapis.com')
            with session.get(url, params=params, headers=headers, timeout=self.timeout,
                             stream=True, allow_redirects=False) as response:
                status = response.status_code
                observe_http_retry('www.googleapis.com', status, response.headers.get('Retry-After'))
                delay = metadata_retry_delay(response.headers.get('Retry-After', ''))
                if status in (429, 500, 502, 503, 504):
                    raise ProviderTemporaryError(AppError('provider_index_http_deferred', status=status),
                                                 retry_after=delay)
                if status == 403:
                    try:
                        document = _json_body(response, check).get('error', {})
                        errors = document.get('errors', []) if isinstance(document, dict) else []
                        quota = isinstance(errors, list) and any(isinstance(error, dict) and
                            error.get('reason') in ('rateLimitExceeded', 'userRateLimitExceeded', 'dailyLimitExceeded')
                            for error in errors)
                    except ProviderError:
                        quota = False
                    if quota:
                        raise ProviderTemporaryError(AppError('provider_index_quota'), retry_after=delay)
                if status != 200:
                    raise ProviderError(AppError('provider_drive_api_http', status=status))
                return _json_body(response, check)
        except (HTTPHostDeferred, HTTPResolutionTimeout):
            raise
        except (requests.ConnectionError, requests.Timeout, requests.exceptions.ChunkedEncodingError):
            raise requests.ConnectionError('Drive API transport failed') from None
        except requests.RequestException:
            raise ProviderError(AppError('provider_drive_api_metadata_invalid')) from None

    def list_folder(self, folder_id, resource_key=None):
        return self.list_folder_checked(folder_id, resource_key)

    def list_folder_checked(self, folder_id, resource_key=None, *, check=None):
        folder_id, resource_key = _valid_id(folder_id), _valid_key(resource_key)
        if check is not None:
            check()
        folder = self._metadata(folder_id, resource_key, {
            'fields': 'id,name,mimeType,trashed', 'supportsAllDrives': 'true'}, check=check)
        if folder.get('id') != folder_id or folder.get('mimeType') != _FOLDER or folder.get('trashed', False) is not False:
            raise _invalid()
        name = _name(folder.get('name'))
        params = {'q': f"'{folder_id}' in parents and trashed = false", 'pageSize': _PAGE_SIZE,
                  'fields': f'kind,nextPageToken,incompleteSearch,files({_ENTRY_FIELDS})',
                  'supportsAllDrives': 'true', 'includeItemsFromAllDrives': 'true'}
        entries, identities, tokens = [], set(), set()
        for _ in range(_MAX_PAGES):
            if check is not None:
                check()
            page = self._metadata(folder_id, resource_key, params, list_files=True, check=check)
            if page.get('incompleteSearch', False) is not False:
                raise ProviderError(AppError('provider_drive_api_listing_incomplete'))
            files = page.get('files', [])
            if page.get('kind') != 'drive#fileList' or not isinstance(files, list) or len(files) > _PAGE_SIZE:
                raise _invalid()
            for item in files:
                entry = _entry(item)
                if entry['id'] in identities:
                    raise ProviderError(AppError('provider_drive_api_listing_incomplete'))
                identities.add(entry['id'])
                entries.append(entry)
            token = page.get('nextPageToken')
            if token is None:
                warning = AppError('provider_drive_api_public_visibility')
                return {'name': name, 'entries': entries, 'complete': True, 'warning': str(warning),
                        'warning_diagnostic': warning}
            if (not isinstance(token, str) or not 1 <= len(token) <= 8192
                    or any(not 33 <= ord(char) <= 126 for char in token) or token in tokens):
                raise ProviderError(AppError('provider_drive_api_listing_incomplete'))
            tokens.add(token)
            params = dict(params, pageToken=token)
        raise ProviderError(AppError('provider_drive_api_inventory_limit'))
