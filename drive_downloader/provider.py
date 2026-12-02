"""Read-only public Google Drive adapter, with bounded and explicit HTML discovery.

The link selectors follow gdown 6.5.1's embeddedfolderview approach. Google does
not publish a completeness contract for that endpoint. ``complete`` means this
observed page passed structural checks, never that an independent remote count
was verified. Transfers and durable state belong to the application.
"""
from __future__ import annotations

import math
import re
import threading
import time
from email.utils import parsedate_to_datetime
from urllib.parse import parse_qs, urlencode, urljoin, urlsplit, urlunsplit

import requests
from bs4 import BeautifulSoup

from .drive_requests import new_drive_session
from .errors import AppError
from .request_pacing import observe_http_retry, wait_for_http_host, wait_for_redirect_retry


class ProviderError(RuntimeError):
    """A source cannot be safely interpreted or accessed."""

    def __init__(self, message):
        self.diagnostic = message if isinstance(message, AppError) else None
        super().__init__(str(message))


class ProviderTemporaryError(ProviderError):
    """A recognized temporary restriction; the scheduler must defer retrying."""

    def __init__(self, message: str | AppError, *, retry_after: float = 3600.0,
                 throttled: bool = True):
        super().__init__(message)
        self.retry_after = retry_after
        self.throttled = throttled


_ID = re.compile(r"[A-Za-z0-9_-]{10,200}\Z")
_KEY = re.compile(r"[A-Za-z0-9_-]{1,256}\Z")
PUBLIC_WARNING = str(AppError('provider_public_listing_unverified'))


def metadata_retry_delay(value):
    try:
        delay = float(value)
        if math.isfinite(delay) and delay >= 0:
            return delay
    except (ValueError, TypeError):
        pass
    try:
        return max(0, parsedate_to_datetime(value).timestamp() - time.time())
    except (ValueError, TypeError, OverflowError):
        return 3600.0


def _valid_id(value: str) -> str:
    if not isinstance(value, str) or not _ID.fullmatch(value):
        raise ProviderError(AppError('provider_drive_id_invalid'))
    return value


def _valid_key(value: str | None) -> str | None:
    if value is not None and (not isinstance(value, str) or not _KEY.fullmatch(value)):
        raise ProviderError(AppError('provider_resource_key_invalid'))
    return value


def _google_url(url: str, *, download: bool = False) -> str:
    try:
        parsed = urlsplit(url)
        host = (parsed.hostname or "").lower()
        allowed = host in {"drive.google.com", "docs.google.com"}
        if download:
            allowed = allowed or host == "drive.usercontent.google.com" or host.endswith(
                ".googleusercontent.com"
            )
        if (parsed.scheme != "https" or not allowed or parsed.username is not None
                or parsed.password is not None or parsed.port not in (None, 443)
                or any(ord(c) < 32 for c in url) or "\\" in url):
            raise ValueError
    except ValueError as error:
        raise ProviderError(AppError('provider_google_url_forbidden')) from error
    return url


def _resource_key(url: str) -> str | None:
    values = parse_qs(urlsplit(url).query).get("resourcekey", [])
    if len(values) > 1:
        raise ProviderError(AppError('provider_resource_key_ambiguous'))
    return _valid_key(values[0] if values else None)


class Provider:
    def __init__(self, *, timeout=(10, 30), max_html_bytes=16 * 1024 * 1024,
                 session_factory=new_drive_session):
        self.timeout = timeout
        self.max_html_bytes = max_html_bytes
        self.session_factory = session_factory
        self._local = threading.local()

    @staticmethod
    def parse(source: str) -> dict:
        if not isinstance(source, str):
            raise ProviderError(AppError('provider_folder_source_required'))
        source = source.strip()
        if _ID.fullmatch(source):
            return {"id": source, "resource_key": None}
        _google_url(source)
        parsed = urlsplit(source)
        if parsed.hostname != "drive.google.com":
            raise ProviderError(AppError('provider_drive_folder_required'))
        match = re.fullmatch(r"/(?:drive/(?:u/\d+/)?)?folders/([\w-]+)/?", parsed.path)
        if match:
            folder_id = match[1]
        elif parsed.path in ("/open", "/drive/open"):
            ids = parse_qs(parsed.query).get("id", [])
            if len(ids) != 1:
                raise ProviderError(AppError('provider_folder_id_ambiguous'))
            folder_id = ids[0]
        else:
            raise ProviderError(AppError('provider_folder_link_unsupported'))
        return {"id": _valid_id(folder_id), "resource_key": _resource_key(source)}

    def _session(self):
        if not hasattr(self._local, "session"):
            session = self.session_factory()
            session.headers.update({"User-Agent": "GoogleDriveDirectFolderDownloader/0.1"})
            self._local.session = session
        return self._local.session

    def _get(self, url, *, headers=None, download=False):
        session = self._session()
        origin_host = urlsplit(url).hostname
        for _ in range(6):
            _google_url(url, download=download)
            host = urlsplit(url).hostname
            wait_for_http_host(host)
            response = session.get(url, headers=headers, stream=True,
                                   timeout=self.timeout, allow_redirects=False)
            if response.status_code not in {301, 302, 303, 307, 308}:
                try:
                    delay = observe_http_retry(host, response.status_code, response.headers.get('Retry-After'))
                except BaseException:
                    response.close()
                    raise
                if host != origin_host and delay is not None:
                    response.redirect_host_retry_after = delay
                return response
            location = response.headers.get("Location")
            retry_after = response.headers.get('Retry-After')
            response.close()
            if not location:
                raise ProviderError(AppError('provider_redirect_target_missing'))
            url = urljoin(url, location)
            _google_url(url, download=download)
            wait_for_redirect_retry(retry_after)
        raise ProviderError(AppError('provider_redirect_limit'))

    def _html(self, response) -> str:
        try:
            length = response.headers.get("Content-Length")
            if length and length.isdigit() and int(length) > self.max_html_bytes:
                raise ProviderError(AppError('provider_html_limit'))
            body = bytearray()
            for chunk in response.iter_content(65536):
                if len(body) + len(chunk) > self.max_html_bytes:
                    raise ProviderError(AppError('provider_html_limit'))
                body.extend(chunk)
            return body.decode(response.encoding or "utf-8", errors="replace")
        finally:
            response.close()

    def list_folder(self, folder_id: str, resource_key: str | None = None) -> dict:
        params = {"id": _valid_id(folder_id)}
        if _valid_key(resource_key):
            params["resourcekey"] = resource_key
        # Public resolutions share connection pools, not cookies from old files.
        self._session().cookies.clear()
        response = self._get("https://drive.google.com/embeddedfolderview?" + urlencode(params))
        try:
            response.raise_for_status()
        except requests.HTTPError:
            response.close()
            diagnostic = AppError('provider_listing_http', status=response.status_code)
            error = requests.HTTPError(str(diagnostic), response=response)
            error.diagnostic = diagnostic
            raise error from None
        except Exception:
            response.close()
            raise
        html = self._html(response)
        if not re.search(r"</html\s*>\s*$", html, re.I):
            raise ProviderError(AppError('provider_folder_truncated'))
        soup = BeautifulSoup(html, "html.parser")
        if not soup.title or not soup.title.get_text(strip=True):
            raise ProviderError(AppError('provider_drive_structure_unknown'))
        if soup.select('input[type="password"], form[action*="accounts.google.com"], '
                       '.uc-error-subcaption, #recaptcha, .g-recaptcha'):
            raise ProviderError(AppError('provider_folder_access_restricted'))
        entries, seen = [], set()
        unknown = False
        for anchor in soup.find_all("a", href=True):
            href = urljoin("https://drive.google.com/", anchor["href"])
            parsed = urlsplit(href)
            if parsed.hostname not in {"drive.google.com", "docs.google.com"}:
                continue
            _google_url(href)
            name = anchor.get_text(strip=True)
            file_match = re.fullmatch(r"/file/d/([\w-]+)(?:/(?:view|preview|edit))?/?", parsed.path)
            native_match = re.match(r"/(document|spreadsheets|presentation|forms|drawings)/d/([\w-]+)(?:/|$)", parsed.path)
            if file_match:
                item_id, kind, mime = _valid_id(file_match[1]), "file", "application/octet-stream"
            elif native_match:
                item_id, kind = _valid_id(native_match[2]), "unsupported"
                mime = "application/vnd.google-apps." + {
                    "spreadsheets": "spreadsheet", "forms": "form", "drawings": "drawing"
                }.get(native_match[1], native_match[1])
            elif "/folders/" in parsed.path:
                item_id, kind, mime = self.parse(href)["id"], "folder", "application/vnd.google-apps.folder"
            else:
                if name and parsed.path not in {"/", "/drive", "/drive/"}:
                    unknown = True
                continue
            if not name:
                unknown = True
                continue
            key = (item_id, name, kind)
            if key in seen:
                continue
            seen.add(key)
            entries.append({"id": item_id, "name": name, "kind": kind,
                            "size": None, "md5": None, "mime_type": mime,
                            "resource_key": _resource_key(href)})
        # Do not confuse a login/error page containing a title with an empty folder.
        if not entries and not soup.select(".flip-entries, .flip-empty, #folder-list"):
            raise ProviderError(AppError('provider_empty_folder_unverified'))
        continuation = soup.select('[rel="next"], [data-next-page-token], .load-more, #load-more')
        declared_shortfall = False
        for element in soup.select('[data-total-count], [data-total-items]'):
            for attribute in ("data-total-count", "data-total-items"):
                total = element.get(attribute, "")
                if total.isdigit() and int(total) > len(entries):
                    declared_shortfall = True
        complete = not (unknown or continuation or declared_shortfall)
        warning = AppError('provider_public_listing_unverified' if complete
                           else 'provider_public_listing_incomplete')
        return {"name": soup.title.get_text(strip=True), "entries": entries,
                "complete": complete, "warning": str(warning),
                "warning_diagnostic": warning}

    def open_file(self, file_id: str, resource_key: str | None = None,
                  headers: dict | None = None) -> requests.Response:
        """Return a streamed response; the caller must close it and validate ranges."""
        params = {"id": _valid_id(file_id), "export": "download"}
        if _valid_key(resource_key):
            params["resourcekey"] = resource_key
        allowed_headers = {"range", "if-range", "accept-encoding", "if-match", "if-unmodified-since"}
        if headers and any(k.lower() not in allowed_headers for k in headers):
            raise ProviderError(AppError('provider_download_header_forbidden'))
        request_headers = {"Accept-Encoding": "identity", **(headers or {})}
        url = "https://drive.google.com/uc?" + urlencode(params)
        # Retain cookies within this bounded confirmation/redirect chain only.
        self._session().cookies.clear()
        for _ in range(3):
            response = self._get(url, headers=request_headers, download=True)
            # Preserve rate-limit/error responses for the transfer scheduler,
            # including 416, instead of interpreting their HTML as confirmation.
            if response.status_code >= 400:
                return response
            content_type = response.headers.get("Content-Type", "").lower()
            if ("text/html" not in content_type or
                    "attachment" in response.headers.get("Content-Disposition", "").lower()):
                return response
            html = self._html(response)
            soup = BeautifulSoup(html, "html.parser")
            if soup.select('.g-recaptcha, #recaptcha, input[type="password"], '
                           'form[action*="accounts.google.com"]'):
                raise ProviderError(AppError('provider_google_auth_required'))
            title = " ".join(soup.title.get_text(" ", strip=True).split()) if soup.title else ""
            if (title.casefold() == "google drive - quota exceeded"
                    and "too many users have viewed or downloaded this file recently"
                    in " ".join(soup.get_text(" ", strip=True).split()).casefold()):
                raise ProviderTemporaryError(
                    AppError('provider_download_quota'))
            form = soup.select_one("form#download-form")
            if form is None or form.get("method", "get").lower() != "get":
                raise ProviderError(AppError('provider_public_download_unavailable'))
            url = urljoin(url, form.get("action", ""))
            _google_url(url, download=True)
            parsed = urlsplit(url)
            query = parse_qs(parsed.query)
            for field in form.select('input[type="hidden"][name]'):
                query[field["name"]] = [field.get("value", "")]
            if query.get("id", [file_id]) != [file_id]:
                raise ProviderError(AppError('provider_confirmation_file_mismatch'))
            query["id"] = [file_id]
            if resource_key:
                query["resourcekey"] = [resource_key]
            url = urlunsplit(parsed._replace(query=urlencode(query, doseq=True)))
        raise ProviderError(AppError('provider_confirmation_unresolved'))
