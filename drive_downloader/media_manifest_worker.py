"""Internal bounded manifest fetch worker; URLs stay in stdin/stdout pipes."""
import base64
import json
import re
import time
from datetime import timezone
from email.utils import parsedate_to_datetime
from pathlib import Path
import sys

if __package__ in (None, ''):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from drive_downloader.media_transport import MediaMetadataTransport
from drive_downloader.media_hls import MAX_PLAYLIST_BYTES, MAX_RETRY_SECONDS
from drive_downloader.http_transport import HTTPPolicyError


def retry_delay(headers):
    """Parse RFC 9110 Retry-After without exporting raw header text."""
    value = next((value for key,value in headers.items() if key.lower()=='retry-after'),None)
    if not isinstance(value,str) or len(value)>128:
        return 30
    value = value.strip()
    if re.fullmatch(r'[0-9]+',value):
        return min(int(value),MAX_RETRY_SECONDS)
    try:
        date = parsedate_to_datetime(value)
        if date.tzinfo is None:date=date.replace(tzinfo=timezone.utc)
        return min(MAX_RETRY_SECONDS,max(0,date.timestamp()-time.time()))
    except (ValueError,TypeError,OverflowError):
        return 30


def fetch_manifest(url, transport=None):
    client = transport if transport is not None else MediaMetadataTransport(
        max_requests=1, max_body=MAX_PLAYLIST_BYTES, max_total=MAX_PLAYLIST_BYTES)
    response = client.open(url)
    if response.status in (403,410):
        return {'ok': False, 'code': 'hls_manifest_reference_refused', 'retry_after': retry_delay(response.headers)}
    if response.status in (429,500,502,503,504):
        return {'ok': False, 'code': 'hls_manifest_retry', 'retry_after': retry_delay(response.headers)}
    if response.status != 200:
        return {'ok': False, 'code': 'hls_manifest_http_status'}
    return {'ok': True, 'url': response.url,
            'body': base64.b64encode(response.body).decode('ascii')}


def main():
    if not sys.flags.isolated:
        return 2
    try:
        payload = sys.stdin.buffer.read(65537)
        if len(payload) > 65536:
            raise ValueError()
        request = json.loads(payload)
        if (not isinstance(request, dict) or set(request) != {'schema_version','url'}
                or type(request['schema_version']) is not int or request['schema_version'] != 1):
            raise ValueError()
        result = fetch_manifest(request['url'])
    except HTTPPolicyError:
        result = {'ok': False, 'code': 'media_network_policy_rejected'}
    except Exception:
        result = {'ok': False, 'code': 'hls_manifest_fetch_failed'}
    sys.stdout.write(json.dumps(result, ensure_ascii=False, allow_nan=False) + '\n')
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
