"""Ephemeral direct media references. Never persist or export transfer URLs."""
from dataclasses import dataclass, field

from .http_transport import HTTPPolicyError, validate_url
from .media_catalog import MediaCatalogError, MediaItem, MediaSelection


def validate_reference_headers(info, row):
    harmless = {'accept', 'accept-encoding', 'accept-language', 'user-agent', 'referer', 'sec-fetch-mode'}
    for headers in (info.get('http_headers', {}), row.get('http_headers', {})):
        if not isinstance(headers, dict) or any(not isinstance(key, str) or key.lower() not in harmless for key in headers):
            raise MediaCatalogError('media_transfer_headers_unsupported')
    if info.get('cookies') or row.get('cookies'):
        raise MediaCatalogError('media_transfer_reference_unsupported')


@dataclass(frozen=True)
class DirectMediaReference:
    catalog: MediaItem
    selection: MediaSelection
    url: str = field(repr=False, compare=False)

    format_id: str | None = None

    @staticmethod
    def _chosen(catalog, selection, format_id):
        chosen = selection.resolve(catalog)
        if format_id is not None:
            chosen = tuple(fmt for fmt in chosen if fmt.format_id == format_id)
            if not chosen:
                raise MediaCatalogError('media_selection_format_unavailable')
        if len(chosen) != 1:
            raise MediaCatalogError('media_merge_required')
        if chosen[0].delivery != 'direct':
            raise MediaCatalogError('media_segmented_required')
        return chosen[0]

    def __post_init__(self):
        self._chosen(self.catalog, self.selection, self.format_id)
        object.__setattr__(self, 'url', validate_url(self.url))

    def public_metadata(self):
        return {'catalog': self.catalog.to_dict(), 'selection': self.selection.to_dict()}

    @classmethod
    def from_extractor(cls, info, selection, format_id=None):
        catalog = MediaItem.from_extractor(info)
        chosen = cls._chosen(catalog, selection, format_id)
        row = next(row for row in info['formats'] if row['format_id'] == chosen.format_id)
        # We do not inherit backend credentials or site-specific authority. A
        # public file requiring Referer or other dropped hints may fail normally;
        # no cookie/authentication fallback or header disguise is attempted.
        validate_reference_headers(info, row)
        if any(row.get(key) for key in ('cookies', 'fragments', 'manifest_url')) or info.get('cookies'):
            raise MediaCatalogError('media_transfer_reference_unsupported')
        return cls(catalog, selection, row.get('url'), format_id)

    def open(self, client, headers=None):
        """Use the engine-owned pinned client; each connection revalidates DNS."""
        allowed = {'range', 'if-range', 'accept-encoding'}
        if any(not isinstance(key, str) or key.lower() not in allowed for key in (headers or {})):
            raise HTTPPolicyError('Unsupported media transfer header')
        return client.open(self.url, headers=headers)


@dataclass(frozen=True)
class HLSMediaReference(DirectMediaReference):
    """Ephemeral selected manifest; never open it as a direct media file."""

    @staticmethod
    def _chosen(catalog, selection, format_id):
        chosen = selection.resolve(catalog)
        if format_id is not None:
            chosen = tuple(fmt for fmt in chosen if fmt.format_id == format_id)
        if len(chosen) != 1:
            raise MediaCatalogError('media_selection_format_unavailable')
        if chosen[0].delivery != 'hls':
            raise MediaCatalogError('media_protocol_unsupported')
        return chosen[0]

    @classmethod
    def from_extractor(cls, info, selection, format_id=None):
        catalog = MediaItem.from_extractor(info)
        chosen = cls._chosen(catalog, selection, format_id)
        row = next(row for row in info['formats'] if row['format_id'] == chosen.format_id)
        validate_reference_headers(info, row)
        # Backend fragments and master manifest_url are not transfer authority.
        # Re-fetch and parse the explicitly selected format's own manifest URL.
        return cls(catalog, selection, row.get('url'), format_id)

    def open(self, client, headers=None):
        raise HTTPPolicyError('HLS requires segment planning')

    def load_plan(self, *, timeout=30, cancel_event=None, interpreter=None, transport=None):
        from .media_hls import fetch_media_playlist, load_hls_plan
        if transport is not None:  # Explicit owned fixture only.
            return fetch_media_playlist(self.url, transport=transport)
        return load_hls_plan(self.url, timeout=timeout, cancel_event=cancel_event, interpreter=interpreter)
