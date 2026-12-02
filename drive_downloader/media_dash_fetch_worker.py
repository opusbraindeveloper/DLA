"""Isolated bounded HTTP fetch for one DASH manifest or byte-range resource."""
import base64
import json
import re
import sys
from pathlib import Path

if __package__ in (None, ''):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from drive_downloader.http_transport import HTTPPolicyError, PinnedHTTPClient, strong_etag as _strong_etag
from drive_downloader.media_dash_sidx import MAX_BODY_BYTES, MAX_INTEGER
from drive_downloader.media_manifest_worker import retry_delay


RETRY_STATUSES = (403, 410, 429, 500, 502, 503, 504)
MAX_INPUT_BYTES = 65_536
_CONTENT_RANGE = re.compile(r'bytes ([0-9]{1,19})-([0-9]{1,19})/([0-9]{1,19})\Z')


def _result(code, **fields):
    return {'ok': False, 'code': code, **fields}


def _header(headers, name):
    for key, value in headers.items():
        if isinstance(key, str) and key.lower() == name:
            return value
    return None


def _length(value):
    if not isinstance(value, str) or not re.fullmatch(r'[0-9]{1,19}', value.strip()):
        return None
    result = int(value.strip())
    return result if result <= MAX_INTEGER else None


def fetch_resource(url, *, offset=None, length=None, client=None):
    """Fetch one manifest (200) or exact range (206), with bounded output.

    `client` injection is for owned fixtures only; production uses the pinned
    public-network client.
    """
    if ((offset is None) != (length is None) or
            (offset is not None and (type(offset) is not int or offset < 0 or
             type(length) is not int or not 1 <= length <= MAX_BODY_BYTES or
             offset > MAX_INTEGER - length))):
        return _result('dash_resource_request_invalid')
    ranged = offset is not None
    client = client if client is not None else PinnedHTTPClient()
    try:
        normalized_url = client.validate_url(url)
    except HTTPPolicyError:
        return _result('media_network_policy_rejected')
    except Exception:
        return _result('dash_resource_request_invalid')

    headers = {'Accept-Encoding': 'identity'}
    if ranged:
        headers['Range'] = f'bytes={offset}-{offset + length - 1}'
    response = None
    try:
        response = client.open(normalized_url, headers=headers)
        status = response.status_code
        if status in RETRY_STATUSES:
            return _result('dash_resource_http_retry', status=status,
                           retry_after=retry_delay(response.headers))
        if ranged:
            if status == 200:
                return _result('dash_resource_range_mismatch')
            if status != 206:
                return _result('dash_resource_http_status')
        elif status != 200:
            return _result('dash_resource_http_status')

        content_encoding = _header(response.headers, 'content-encoding')
        if content_encoding is not None and (
                not isinstance(content_encoding, str) or
                content_encoding.strip().lower() not in ('', 'identity')):
            return _result('dash_resource_encoding')

        declared_length = None
        raw_length = _header(response.headers, 'content-length')
        if raw_length is not None:
            declared_length = _length(raw_length)
            if declared_length is None:
                return _result('dash_resource_length_invalid')
        total = None
        if ranged:
            content_range = _header(response.headers, 'content-range')
            match = _CONTENT_RANGE.fullmatch(content_range) if isinstance(content_range, str) else None
            if match is None:
                return _result('dash_resource_range_mismatch')
            first, last, total = map(int, match.groups())
            if (first != offset or last != offset + length - 1 or total <= last or
                    total > MAX_INTEGER):
                return _result('dash_resource_range_mismatch')
            if declared_length is not None and declared_length != length:
                return _result('dash_resource_range_mismatch')
        else:
            if declared_length is not None and declared_length > MAX_BODY_BYTES:
                return _result('dash_resource_limit')

        body = bytearray()
        expected = length if ranged else declared_length
        limit = length if ranged else MAX_BODY_BYTES
        for chunk in response.iter_content(64 * 1024):
            if not isinstance(chunk, bytes):
                return _result('dash_resource_fetch_failed')
            if len(body) + len(chunk) > limit:
                return _result('dash_resource_range_mismatch' if ranged else 'dash_resource_limit')
            body.extend(chunk)
        if expected is not None and len(body) != expected:
            return _result('dash_resource_range_mismatch' if ranged else 'dash_resource_length_invalid')
        if ranged and len(body) != length:
            return _result('dash_resource_range_mismatch')
        final_url = client.validate_url(response.url)
        return {'ok': True, 'url': final_url,
                'body': base64.b64encode(body).decode('ascii'),
                'total': total if ranged else declared_length,
                'etag': _strong_etag(_header(response.headers, 'etag'))}
    except HTTPPolicyError:
        return _result('media_network_policy_rejected')
    except Exception:
        return _result('dash_resource_fetch_failed')
    finally:
        if response is not None:
            try:
                response.close()
            except Exception:
                pass


def _no_duplicate_keys(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError('duplicate key')
        result[key] = value
    return result


def main():
    if not sys.flags.isolated:
        return 2
    try:
        payload = sys.stdin.buffer.read(MAX_INPUT_BYTES + 1)
        if len(payload) > MAX_INPUT_BYTES:
            raise ValueError()
        request = json.loads(payload.decode('utf-8'), object_pairs_hook=_no_duplicate_keys)
        if (not isinstance(request, dict) or
                set(request) != {'schema_version', 'url', 'offset', 'length'} or
                type(request['schema_version']) is not int or request['schema_version'] != 1):
            raise ValueError()
        result = fetch_resource(request['url'], offset=request['offset'], length=request['length'])
    except HTTPPolicyError:
        result = _result('media_network_policy_rejected')
    except Exception:
        result = _result('dash_resource_request_invalid')
    sys.stdout.write(json.dumps(result, ensure_ascii=True, allow_nan=False) + '\n')
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
