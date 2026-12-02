"""Read literal CSS URL references and fetch a bounded set of stylesheets."""
from concurrent.futures import FIRST_COMPLETED, Future, wait
import re
from threading import BoundedSemaphore, Thread
from time import monotonic
from urllib.parse import urldefrag, urljoin

from requests import RequestException, Timeout

from .http_transport import HTTPPolicyError
from .request_pacing import request_cancellation_check


STYLESHEET_LIMIT = 8
STYLESHEET_BYTES = 256 * 1024
STYLESHEET_SECONDS = 3
_STYLESHEET_SLOTS = BoundedSemaphore(12)


SPACE = r'[\t\n\f\r ]'
HEX = r'(?:[0-9a-f]{6}|[0-9a-f]{1,5}(?![0-9a-f]))'
ESCAPE = rf'\\(?:{HEX}(?:\r\n|\r(?!\n)|[\t\n\f ]|(?!{SPACE}))|\r\n|\r(?!\n)|[^0-9a-f\r])'
DOUBLE = rf'"(?:{ESCAPE}|[^"\\\n\f\r])*"'
SINGLE = rf"'(?:{ESCAPE}|[^'\\\n\f\r])*'"
BARE = rf'(?:{ESCAPE}|[^"()\'\\\t\n\f\r ])+'
COMMENT = r'/\*(?:[^*]|\*(?!/))*\*/'
TRIVIA = rf'(?:{SPACE}|{COMMENT})*'
IMPORT_TAIL = rf'(?:{DOUBLE}|{SINGLE}|{COMMENT}|/(?!\*)|[^;{{}}/"\'])*(?:;|$)'
IMPORT = (rf'@import(?![\w\\-]){TRIVIA}'
          rf'(?:url\({SPACE}*(?P<import_url>{DOUBLE}|{SINGLE}|{BARE}){SPACE}*\)'
          rf'|(?P<import_string>{DOUBLE}|{SINGLE})){IMPORT_TAIL}')
PRELUDE = re.compile(
    rf'{TRIVIA}(?:{IMPORT}|(?P<header>@charset{TRIVIA}{DOUBLE}{TRIVIA};'
    rf'|@layer{SPACE}+[\w-][\w., \t\n\f\r-]*;))', re.IGNORECASE,
)
TOKENS = re.compile(
    rf'(?P<font_face>@font-face{TRIVIA}\{{)|{IMPORT}|'
    rf'/\*[\s\S]*?(?:\*/|$)|{DOUBLE}|{SINGLE}|'
    rf'(?<![\w#@.\\-])url\({SPACE}*(?P<reference>{DOUBLE}|{SINGLE}|{BARE}){SPACE}*\)|'
    rf'(?P<close_block>\}})',
    re.IGNORECASE,
)
ESCAPED_CHAR = re.compile(
    rf'\\(?:(?P<hex>[0-9a-f]{{1,6}})(?:\r\n|{SPACE})?|(?P<char>\r\n|[\s\S]))',
    re.IGNORECASE,
)


def _unescape(match):
    if hexadecimal := match.group('hex'):
        point = int(hexadecimal, 16)
        return chr(point) if 0 < point <= 0x10FFFF and not 0xD800 <= point <= 0xDFFF else '\ufffd'
    character = match.group('char')
    return '' if character in ('\r\n', '\r', '\n', '\f') else character


def _css_reference(reference):
    if reference[0] in ('"', "'"):
        reference = reference[1:-1]
    return ESCAPED_CHAR.sub(_unescape, reference)


def css_urls(css):
    inside_font_face = False
    for token in TOKENS.finditer(css):
        if token.lastgroup == 'font_face':
            inside_font_face = True
        elif token.lastgroup == 'close_block':
            inside_font_face = False
        elif not inside_font_face and (reference := token.group('reference')):
            yield _css_reference(reference)


def css_imports(css):
    """Read import references in the stylesheet prelude before style rules."""
    offset = 0
    imported = False
    while token := PRELUDE.match(css, offset):
        if reference := token.group('import_url') or token.group('import_string'):
            imported = True
            yield _css_reference(reference)
        elif imported:
            break
        offset = token.end()


def stylesheet_url(client, base, reference):
    reference = reference.strip().replace(' ', '%20')
    if not reference or reference.startswith('#'):
        return None
    try:
        return client.validate_url(urldefrag(urljoin(base, reference)).url)
    except ValueError:
        return None


def _fetch_stylesheet(client, url, deadline):
    def check():
        if monotonic() >= deadline:
            raise Timeout('Stylesheet review timed out')

    check()
    with request_cancellation_check(check), client.open(url) as response:
        content_type = response.headers.get('Content-Type', '').partition(';')[0].strip().lower()
        if response.status_code != 200 or content_type != 'text/css':
            return url, '', True
        chunks = []
        for chunk in response.iter_content(16384, limit=STYLESHEET_BYTES + 1):
            check()
            chunks.append(chunk)
        body = b''.join(chunks)
        return response.url, body[:STYLESHEET_BYTES].decode('utf-8-sig', errors='replace'), len(body) > STYLESHEET_BYTES


def _stylesheet_worker(future, client, url, deadline):
    try:
        result = _fetch_stylesheet(client, url, deadline)
    except (RequestException, HTTPPolicyError):
        result = url, '', True
    except Exception as error:
        future.set_exception(error)
        return
    finally:
        _STYLESHEET_SLOTS.release()
    future.set_result(result)


def linked_stylesheets(client, urls, review_deadline, *, page_url):
    """Discover imports as sheets finish, sharing one count and time budget."""
    deadline = min(review_deadline, monotonic() + STYLESHEET_SECONDS)
    pending = {}
    seen = {page_url}
    results = {}
    final_urls = set()
    submitted = 0
    limited = False

    def schedule(candidates):
        nonlocal submitted, limited
        for url in candidates:
            if not url or url in seen:
                continue
            if (submitted == STYLESHEET_LIMIT or monotonic() >= deadline
                    or not _STYLESHEET_SLOTS.acquire(blocking=False)):
                limited = True
                break
            future = Future()
            worker = Thread(target=_stylesheet_worker, args=(future, client, url, deadline),
                            name='dla-stylesheet', daemon=True)
            try:
                worker.start()
            except RuntimeError:
                _STYLESHEET_SLOTS.release()
                limited = True
                break
            seen.add(url)
            pending[future] = submitted
            submitted += 1

    schedule(urls)
    while pending:
        done, _ = wait(pending, timeout=max(0, deadline - monotonic()), return_when=FIRST_COMPLETED)
        if not done:
            limited = True
            break
        finished = sorted(done, key=pending.__getitem__)
        for future in finished:
            seen.add(future.result()[0])
        for future in finished:
            position = pending.pop(future)
            url, css, cut = future.result()
            limited = limited or cut
            if not css or url in final_urls:
                continue
            final_urls.add(url)
            results[position] = (url, css)
            schedule(stylesheet_url(client, url, reference) for reference in css_imports(css))
    return [results[position] for position in sorted(results)], limited
