"""Canonical public links for one YouTube video."""
import re
from urllib.parse import parse_qs, urlsplit


VIDEO_ID = re.compile(r'[a-zA-Z0-9_-]{11}')
WATCH_HOSTS = {'youtube.com', 'www.youtube.com', 'm.youtube.com', 'music.youtube.com'}
EMBED_HOSTS = {'youtube-nocookie.com', 'www.youtube-nocookie.com'}


def video_id(url):
    parsed = urlsplit(url)
    if parsed.scheme != 'https' or parsed.port not in (None, 443) or parsed.username is not None:
        return None
    host, path = parsed.hostname, parsed.path
    if host in {'youtu.be', 'www.youtu.be'}:
        value = path.removeprefix('/')
    elif host in WATCH_HOSTS and path == '/watch':
        entries = parse_qs(parsed.query, keep_blank_values=True).get('v', ())
        value = entries[0] if len(entries) == 1 else ''
    elif host in WATCH_HOSTS | EMBED_HOSTS and path.startswith('/embed/'):
        value = path.removeprefix('/embed/')
    elif host in WATCH_HOSTS and path.startswith('/shorts/'):
        value = path.removeprefix('/shorts/')
    else:
        return None
    return value if VIDEO_ID.fullmatch(value) else None
