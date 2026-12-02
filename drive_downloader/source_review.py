"""Inspect the public response to a pasted URL without saving a transfer."""
from base64 import b64encode
from itertools import chain
from pathlib import PurePosixPath
import re
from time import monotonic
from urllib.parse import unquote, urldefrag, urljoin, urlsplit

from bs4 import BeautifulSoup
from requests import RequestException

from .errors import AppError
from .http_transport import HTTPPolicyError
from .page_metadata import microdata_asset_refs, script_asset_refs
from .page_styles import css_imports, css_urls, linked_stylesheets, stylesheet_url
from .storage import safe_name


HTML_LIMIT = 2 * 1024 * 1024
ASSET_LIMIT = 500
THUMBNAIL_LIMIT = 384 * 1024
PAGE_ANALYSIS_SECONDS = 20
HTML_TYPES = {'text/html', 'application/xhtml+xml'}
IMAGE_TYPES = {'image/avif', 'image/gif', 'image/jpeg', 'image/png', 'image/webp'}
IMAGE_EXT = {'.avif', '.gif', '.jpeg', '.jpg', '.png', '.webp', '.svg', '.bmp', '.tiff', '.ico', '.mng'}
VIDEO_EXT = {'.m4v', '.mov', '.mp4', '.mpeg', '.ogv', '.webm', '.mkv'}
AUDIO_EXT = {'.aac', '.flac', '.m4a', '.mp3', '.oga', '.ogg', '.opus', '.wav'}
FILE_EXT = {'.7z', '.csv', '.docx', '.epub', '.gz', '.iso', '.ods', '.odt', '.pdf', '.pptx',
            '.rar', '.srt', '.tar', '.torrent', '.txt', '.vtt', '.xlsx', '.xz', '.zip'}
MEDIA_TYPES = {'image': 'image', 'video': 'video', 'audio': 'audio'}
MEDIA_HOSTS = {'youtube.com', 'youtu.be', 'youtube-nocookie.com', 'vimeo.com', 'dailymotion.com', 'twitch.tv'}
RENDERED_KINDS = {'image', 'video', 'audio', 'file', 'link'}
SRCSET_SEPARATOR = re.compile(r'[\t\n\f\r ,]*')
SRCSET_URL = re.compile(r'[^\t\n\f\r ]+')
SRCSET_DESCRIPTORS = re.compile(r'(?:[^,(]+|\([^)]*(?:\)|$))*')


def content_type(response):
    return response.headers.get('Content-Type', '').partition(';')[0].strip().lower()


def asset_kind(url):
    extension = PurePosixPath(unquote(urlsplit(url).path)).suffix.lower()
    for kind, extensions in (('image', IMAGE_EXT), ('video', VIDEO_EXT), ('audio', AUDIO_EXT), ('file', FILE_EXT)):
        if extension in extensions:
            return kind
    return None


def media_page_host(host):
    return any(host == domain or host.endswith('.' + domain) for domain in MEDIA_HOSTS)


class GalleryRenderUnavailable(Exception):
    """The renderer could not complete this page review."""


def _asset_name(url, kind, position):
    return safe_name(unquote(PurePosixPath(urlsplit(url).path).name) or f'{kind}-{position}')


def _srcset_urls(value):
    """Read URL tokens with HTML's comma and ASCII whitespace rules."""
    offset = 0
    while offset < len(value):
        start = SRCSET_SEPARATOR.match(value, offset).end()
        if start == len(value):
            break
        token = SRCSET_URL.match(value, start)
        reference = token.group()
        offset = token.end()
        if reference.endswith(','):
            yield reference.rstrip(',')
        else:
            yield reference
            # Commas in parenthesized descriptors do not start candidates.
            offset = SRCSET_DESCRIPTORS.match(value, offset).end()


def _asset_refs(tag):
    name = tag.name
    if name == 'script':
        yield from script_asset_refs(tag)
        return
    if name == 'link':
        kind = MEDIA_TYPES.get(tag.get('as'))
        if kind and 'preload' in tag.get('rel', []):
            if tag.get('href'):
                yield tag['href'], kind
            if kind == 'image':
                for reference in _srcset_urls(tag.get('imagesrcset', '')):
                    yield reference, kind
        return
    if name == 'meta':
        field = str(tag.get('property') or tag.get('name') or '').lower()
        for prefix, kind in (('og:image', 'image'), ('twitter:image', 'image'), ('og:video', 'video'), ('og:audio', 'audio')):
            if field in (prefix, prefix + ':url', prefix + ':secure_url') and tag.get('content'):
                yield tag['content'], kind
        return
    if name == 'a':
        if tag.get('href'):
            yield tag['href'], 'file' if tag.has_attr('download') else None
        return
    if name in ('iframe', 'embed', 'object'):
        reference = tag.get('data' if name == 'object' else 'src')
        if reference:
            kind = MEDIA_TYPES.get(str(tag.get('type', '')).partition('/')[0].lower())
            yield reference, kind or 'embed'
        return
    if name == 'image':
        if reference := tag.get('href') or tag.get('xlink:href'):
            yield reference, 'image'
        return
    if name == 'track':
        if tag.get('src'):
            yield tag['src'], 'file'
        return
    if name == 'video' and tag.get('poster'):
        yield tag['poster'], 'image'
    context = tag.parent.name if name == 'source' and tag.parent else name
    kind = {'img': 'image', 'picture': 'image', 'video': 'video', 'audio': 'audio'}.get(context)
    for attribute in ('src', 'data-src', 'data-original', 'data-lazy-src', 'data-original-src'):
        if tag.get(attribute):
            yield tag[attribute], kind
    for attribute in ('srcset', 'data-srcset', 'data-lazy-srcset'):
        for reference in _srcset_urls(tag.get(attribute, '')):
            yield reference, kind


def _inline_style_refs(document):
    for tag in document.find_all(lambda tag: tag.name == 'style' or tag.has_attr('style')):
        for css in (tag.get('style'), tag.string if tag.name == 'style' else None):
            if css:
                for reference in css_urls(css):
                    yield tag, reference, 'css-image'


def _stylesheet_urls(document, base, client):
    for tag in document.find_all(('link', 'style')):
        if tag.name == 'link' and 'stylesheet' in {rel.lower() for rel in tag.get('rel', [])}:
            yield stylesheet_url(client, base, tag.get('href', ''))
        if tag.name == 'style' and tag.string and tag.get('type', 'text/css').strip().lower() in ('', 'text/css'):
            for reference in css_imports(tag.string):
                yield stylesheet_url(client, base, reference)


def page_assets(body, page, client, *, review_deadline=None):
    document = BeautifulSoup(body, 'html.parser')
    title = ' '.join(document.title.stripped_strings)[:160] if document.title else ''
    base_tag = document.find('base', href=True)
    try:
        base = client.validate_url(urljoin(page, base_tag['href'])) if base_tag else page
    except ValueError:
        base = page
    found = {}
    tags = document.find_all(('img', 'image', 'source', 'video', 'audio', 'track', 'a',
                              'meta', 'link', 'iframe', 'embed', 'object', 'script'))
    inline_refs = chain(((tag, reference, guessed) for tag in tags
                         for reference, guessed in chain(_asset_refs(tag), microdata_asset_refs(tag))),
                        _inline_style_refs(document))
    limited = False

    def stylesheet_refs():
        nonlocal limited
        if review_deadline is None:
            return
        stylesheets, limited = linked_stylesheets(client, _stylesheet_urls(document, base, client),
                                                 review_deadline, page_url=page)
        for sheet_url, css in stylesheets:
            for reference in css_urls(css):
                yield None, reference, 'css-image', sheet_url

    for tag, reference, guessed, reference_base in chain(
            ((tag, reference, guessed, base) for tag, reference, guessed in inline_refs), stylesheet_refs()):
        if not isinstance(reference, str):
            continue
        reference = reference.strip()
        if not reference or reference.startswith('#'):
            continue
        if guessed == 'css-image':
            reference = reference.replace(' ', '%20')
        try:
            url = client.validate_url(urldefrag(urljoin(reference_base, reference)).url)
        except ValueError:
            continue
        if url == page or url in found:
            continue
        extension_kind = asset_kind(url)
        if guessed == 'css-image' and extension_kind != 'image':
            continue
        kind = extension_kind or guessed
        if guessed == 'video' and not extension_kind and media_page_host(urlsplit(url).hostname):
            kind = 'embed'
        if kind == 'embed' and not media_page_host(urlsplit(url).hostname):
            continue
        if not kind or kind in ('audio', 'video') and PurePosixPath(urlsplit(url).path).suffix.lower() in ('.m3u8', '.mpd'):
            continue
        if len(found) >= ASSET_LIMIT:
            return title, list(found.values()), True
        name = str(tag.get('title') or '').strip() if kind == 'embed' else ''
        name = safe_name(name) if name else _asset_name(url, kind, len(found) + 1)
        found[url] = {'url': url, 'name': name, 'kind': kind}
    return title, list(found.values()), limited


def _add_rendered_assets(page, client, items, renderer, deadline):
    if monotonic() >= deadline or len(items) >= ASSET_LIMIT:
        return True
    try:
        discoveries, limited = renderer(page, deadline=deadline)
    except GalleryRenderUnavailable:
        return True
    seen = {page, *(item['url'] for item in items)}
    for reference, kind in discoveries:
        if not isinstance(reference, str) or not isinstance(kind, str) or kind not in RENDERED_KINDS:
            continue
        try:
            url = client.validate_url(urldefrag(reference).url)
        except ValueError:
            continue
        if kind in ('link', 'file'):
            kind = asset_kind(url) or ('file' if kind == 'file' else None)
            if kind is None:
                continue
        if url in seen or (kind in ('video', 'audio') and
                           PurePosixPath(urlsplit(url).path).suffix.lower() in ('.m3u8', '.mpd')):
            continue
        if len(items) >= ASSET_LIMIT:
            return True
        seen.add(url)
        items.append({'url': url, 'name': _asset_name(url, kind, len(items) + 1), 'kind': kind})
    return limited


def inspect_source(registry, source, *, renderer=None):
    review_deadline = monotonic() + PAGE_ANALYSIS_SECONDS
    if not isinstance(source, str) or not source.strip():
        raise AppError('provider_url_required')
    source = source.strip()
    provider = registry.select(source)
    info = provider.parse(source)
    basic = {'kind': 'source', 'provider': info.get('provider', 'google-drive'),
             'item_type': info.get('kind', 'folder')}
    if basic['provider'] != 'http':
        return basic
    if media_page_host(provider.admission_host):
        return {'kind': 'media'}
    basic['name'] = provider.name
    try:
        with provider.client.open(provider.source) as response:
            if response.status_code >= 400:
                raise AppError('source_review_http', status=response.status_code)
            media_type = content_type(response)
            attachment = response.headers.get('Content-Disposition', '').partition(';')[0].strip().lower() == 'attachment'
            if response.status_code == 200 and media_type.startswith('video/') and not attachment:
                return {'kind': 'media', 'allow_original_file': True}
            if (response.status_code != 200 or media_type not in HTML_TYPES
                    or attachment):
                return basic
            body = b''.join(response.iter_content(65536, limit=HTML_LIMIT + 1))
            page = response.url
        title, items, truncated = page_assets(body[:HTML_LIMIT], page, provider.client, review_deadline=review_deadline)
    except RequestException as error:
        diagnostic = getattr(error, 'diagnostic', None)
        raise (diagnostic if isinstance(diagnostic, AppError) else AppError('source_review_network')) from None
    if renderer is not None:
        partially_rendered = _add_rendered_assets(page, provider.client, items, renderer, review_deadline)
        truncated = truncated or partially_rendered
    if items:
        return {'kind': 'gallery', 'title': title, 'items': items,
                'truncated': truncated or len(body) > HTML_LIMIT}
    return {'kind': 'media', 'allow_html_file': True}


def source_thumbnail(client, url):
    if not isinstance(url, str):
        return None
    try:
        with client.open(url) as response:
            mime = content_type(response)
            if response.status_code != 200 or mime not in IMAGE_TYPES:
                return None
            body = b''.join(response.iter_content(65536, limit=THUMBNAIL_LIMIT + 1))
    except (HTTPPolicyError, RequestException):
        return None
    if not body or len(body) > THUMBNAIL_LIMIT:
        return None
    return f'data:{mime};base64,{b64encode(body).decode("ascii")}'
