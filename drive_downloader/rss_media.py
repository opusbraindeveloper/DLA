"""Bounded public RSS 2.0 media enclosures through the shared transfer queue."""
from dataclasses import dataclass
import hashlib
from pathlib import PurePosixPath
import re
from urllib.parse import unquote, urlsplit
import xml.etree.ElementTree as ET

from .errors import AppError
from .http_transport import strong_etag
from .provider import ProviderTemporaryError
from .request_pacing import check_request_cancellation
from .storage import safe_name


MAX_FEED_BYTES = 2 * 1024 * 1024
MAX_ITEMS = 2000
_MARKER = 'rss+'
_FEED_TYPES = {'application/rss+xml', 'application/xml', 'text/xml'}
_EXTENSIONS = {'audio/mpeg': '.mp3', 'audio/mp4': '.m4a', 'audio/aac': '.aac',
               'audio/ogg': '.ogg', 'application/ogg': '.ogg', 'video/mp4': '.mp4',
               'video/webm': '.webm'}
_CHECKPOINT = re.compile(r'"dla-rss:([a-f0-9]{64}):[a-f0-9]{64}:(.*)"')


@dataclass(frozen=True)
class Episode:
    ident: str
    name: str
    url: str
    size: int | None


def _media_type(value):
    return value == 'application/ogg' or re.fullmatch(r'(?:audio|video)/[a-z0-9][a-z0-9!#$&^_.+-]{0,120}', value) is not None


def _element_text(element, name):
    node = element.find(name)
    return ''.join(node.itertext()).strip() if node is not None else ''


def _defer(headers):
    retry = headers.get('Retry-After', '')
    delay = max(30, int(retry)) if re.fullmatch(r'[0-9]{1,8}', retry) else 60
    raise ProviderTemporaryError(AppError('provider_rss_deferred'), retry_after=delay)


class RSSMediaProvider:
    provider_id = 'rss-media'
    accept_html = False
    inventory_size_is_estimate = True
    unexpected_html_code = 'provider_rss_episode_unavailable'

    def __init__(self, source, client):
        self.client = client
        self.url = self._url(source)
        self.identity = hashlib.sha256(('rss-media\0' + self.url).encode()).hexdigest()
        self.retry_scope = hashlib.sha256(urlsplit(self.url).netloc.encode()).hexdigest()

    def _url(self, source):
        return self.client.validate_url(source.removeprefix(_MARKER))

    def parse(self, source):
        if self._url(source) != self.url:
            raise AppError('provider_rss_source_invalid')
        return {'id': self.identity, 'resource_key': None, 'provider': self.provider_id, 'kind': 'folder'}

    def _episodes(self):
        check_request_cancellation()
        with self.client.open(self.url, headers={'Accept': 'application/rss+xml, application/xml, text/xml',
                                                'Accept-Encoding': 'identity'}) as response:
            if response.status_code == 429 or 500 <= response.status_code <= 599:
                _defer(response.headers)
            if response.status_code != 200:
                raise AppError('provider_rss_feed_unavailable')
            mime = response.headers.get('Content-Type', '').split(';', 1)[0].strip().lower()
            if mime not in _FEED_TYPES or response.headers.get('Content-Encoding', 'identity').lower() != 'identity':
                raise AppError('provider_rss_feed_invalid')
            data = bytearray()
            for block in response.iter_content(65536):
                check_request_cancellation()
                if len(data) + len(block) > MAX_FEED_BYTES:
                    raise AppError('provider_rss_limit')
                data.extend(block)
        try:
            text = data.decode('utf-8-sig')
            if re.search(r'<!\s*(?:DOCTYPE|ENTITY)\b', text, re.IGNORECASE):
                raise ValueError()
            root = ET.fromstring(text)
        except (ValueError, ET.ParseError):
            raise AppError('provider_rss_feed_invalid') from None
        channels = root.findall('channel')
        if root.tag != 'rss' or root.get('version') != '2.0' or len(channels) != 1:
            raise AppError('provider_rss_feed_invalid')
        channel = channels[0]
        items = channel.findall('item')
        if len(items) > MAX_ITEMS:
            raise AppError('provider_rss_limit')
        episodes = {}
        for item in items:
            check_request_cancellation()
            enclosure = item.findall('enclosure')
            if not enclosure:
                continue
            if len(enclosure) != 1:
                raise AppError('provider_rss_feed_invalid')
            attributes = enclosure[0].attrib
            mime = attributes.get('type', '').strip().lower()
            if not _media_type(mime):
                continue
            length = attributes.get('length', '')
            if not re.fullmatch(r'[0-9]{1,19}', length) or int(length) >= 2**63:
                raise AppError('provider_rss_feed_invalid')
            url = self.client.validate_url(attributes.get('url', ''))
            guid = _element_text(item, 'guid')
            role, key = ('guid', guid) if guid else ('enclosure', url)
            ident = hashlib.sha256((role + '\0' + key).encode()).hexdigest()
            if ident in episodes:
                raise AppError('provider_rss_feed_invalid')
            leaf = PurePosixPath(unquote(urlsplit(url).path)).name
            extension = _EXTENSIONS.get(mime) or PurePosixPath(leaf).suffix
            if not re.fullmatch(r'\.[a-zA-Z0-9]{1,8}', extension):
                extension = '.bin'
            title = _element_text(item, 'title') or PurePosixPath(leaf).stem or 'episode'
            stem = safe_name(title).encode()[:145].decode(errors='ignore')
            name = safe_name(stem + extension)
            episodes[ident] = Episode(ident, name, url, int(length) or None)
        return safe_name(_element_text(channel, 'title') or 'RSS'), episodes

    def list_folder(self, folder_id, resource_key=None):
        if folder_id != self.identity or resource_key is not None:
            raise AppError('provider_rss_source_invalid')
        name, episodes = self._episodes()
        return {'complete': True, 'name': name, 'entries': [
            {'id': episode.ident, 'name': episode.name, 'size': episode.size, 'kind': 'file'}
            for episode in episodes.values()
        ]}

    def open_file(self, file_id, resource_key=None, headers=None):
        if resource_key is not None or not isinstance(file_id, str) or not re.fullmatch(r'[a-f0-9]{64}', file_id):
            raise AppError('provider_transfer_reference_invalid')
        _, episodes = self._episodes()
        episode = episodes.get(file_id)
        if episode is None:
            raise AppError('provider_rss_episode_unavailable')
        scope = hashlib.sha256(episode.url.encode()).hexdigest()
        outgoing = dict(headers or {})
        if 'Range' in outgoing:
            saved = _CHECKPOINT.fullmatch(outgoing.pop('If-Range', ''))
            original = strong_etag(f'"{saved[2]}"') if saved and saved[1] == scope else None
            if original is None:
                outgoing.pop('Range')
            else:
                outgoing['If-Range'] = original
        response = self.client.open(episode.url, headers=outgoing)
        status = response.status_code
        if status == 429 or 500 <= status <= 599:
            response.close()
            _defer(response.headers)
        mime = response.headers.get('Content-Type', '').split(';', 1)[0].strip().lower()
        if status in (401, 403, 404, 410) or (status in (200, 206) and not (
                _media_type(mime) or mime == 'application/octet-stream')):
            response.close()
            raise AppError('provider_rss_episode_unavailable')
        # ETags are scoped to the enclosure URI. Matching wire tags cannot
        # authorize stitching bytes from two unrelated resources.
        wire = strong_etag(response.headers.pop('ETag', None))
        if wire is not None:
            final = hashlib.sha256((response.url or episode.url).encode()).hexdigest()
            bound = strong_etag(f'"dla-rss:{scope}:{final}:{wire[1:-1]}"')
            if bound is not None:
                response.headers['ETag'] = bound
        return response
