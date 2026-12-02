"""Private, exact DASH selection binding; no direct-file fallback or network."""
from dataclasses import dataclass, field
import re

from .http_transport import HTTPPolicyError, validate_url
from .media_catalog import MediaCatalogError, MediaItem
from .media_dash import parse_mpd
from .media_dash_binding import DASHOrigin, FIELD
from .media_reference import DirectMediaReference, validate_reference_headers


def _origin_payload(origin):
    return {'key': list(origin.key), 'period_id': origin.period_id,
            'adaptation_id': origin.adaptation_id, 'representation_id': origin.representation_id,
            'tree_sha256': origin.tree_sha256}


def _origin_from_payload(url, data):
    if (not isinstance(data, dict) or set(data) != {'key', 'period_id', 'adaptation_id', 'representation_id', 'tree_sha256'}
            or not isinstance(data['key'], list) or len(data['key']) != 3
            or any(type(value) is not int or not 0 <= value < limit
                   for value, limit in zip(data['key'], (128, 30000, 512)))
            or not isinstance(data['tree_sha256'], str)
            or not re.fullmatch('[0-9a-f]{64}', data['tree_sha256'])):
        raise MediaCatalogError('media_dash_binding_invalid')
    for name in ('period_id', 'adaptation_id', 'representation_id'):
        value = data[name]
        if value is not None and (not isinstance(value, str) or not value or len(value) > 16384
                or any(ord(c) < 32 or 127 <= ord(c) <= 159 for c in value)):
            raise MediaCatalogError('media_dash_binding_invalid')
    return DASHOrigin(url, tuple(data['key']), data['period_id'], data['adaptation_id'],
                      data['representation_id'], data['tree_sha256'])


@dataclass(frozen=True)
class DASHMediaReference(DirectMediaReference):
    origins: tuple[DASHOrigin, ...] = field(default=(), repr=False)

    @staticmethod
    def _chosen(catalog, selection, format_id):
        chosen = selection.resolve(catalog)
        if format_id is not None:
            chosen = tuple(fmt for fmt in chosen if fmt.format_id == format_id)
        if len(chosen) != 1:
            raise MediaCatalogError('media_selection_format_unavailable')
        if chosen[0].delivery != 'dash':
            raise MediaCatalogError('media_protocol_unsupported')
        return chosen[0]

    def __post_init__(self):
        super().__post_init__()
        if not isinstance(self.origins, tuple) or not 1 <= len(self.origins) <= 128:
            raise MediaCatalogError('media_dash_binding_invalid')
        previous = -1
        digest = None
        for origin in self.origins:
            if not isinstance(origin, DASHOrigin) or origin.manifest_url != self.url:
                raise MediaCatalogError('media_dash_binding_invalid')
            _origin_from_payload(self.url, _origin_payload(origin))
            if origin.key[0] <= previous or (digest is not None and digest != origin.tree_sha256):
                raise MediaCatalogError('media_dash_binding_invalid')
            previous, digest = origin.key[0], origin.tree_sha256

    @classmethod
    def from_extractor(cls, info, selection, format_id=None):
        catalog = MediaItem.from_extractor(info)
        chosen = cls._chosen(catalog, selection, format_id)
        row = next(row for row in info['formats'] if row['format_id'] == chosen.format_id)
        validate_reference_headers(info, row)
        origins = row.get(FIELD)
        if not isinstance(origins, tuple) or not origins or not isinstance(origins[0], DASHOrigin):
            raise MediaCatalogError('media_dash_binding_unavailable')
        return cls(catalog, selection, origins[0].manifest_url, format_id, origins)

    def private_payload(self):
        """Supervisor IPC only. Never return this through the public API."""
        return [_origin_payload(origin) for origin in self.origins]

    @classmethod
    def from_payload(cls, catalog, selection, url, format_id, payload):
        if not isinstance(payload, list) or not 1 <= len(payload) <= 128:
            raise MediaCatalogError('media_dash_binding_invalid')
        return cls(catalog, selection, url, format_id,
                   tuple(_origin_from_payload(url, row) for row in payload))

    def open(self, client, headers=None):
        raise HTTPPolicyError('DASH requires segment planning')

    def load_plans(self, *, timeout=30, cancel_event=None, interpreter=None):
        from .media_dash_fetch import load_dash_plans
        return load_dash_plans(self, timeout=timeout, cancel_event=cancel_event, interpreter=interpreter)

    def bind_manifest(self, body, *, response_url):
        # Redirect/base correlation needs the owned response capture. Until that
        # exists, reject changed final URLs rather than guess relative resolution.
        if validate_url(response_url) != self.url:
            raise MediaCatalogError('media_dash_manifest_redirect_pending')
        manifest = parse_mpd(body, self.url)
        if manifest.tree_sha256 != self.origins[0].tree_sha256:
            raise MediaCatalogError('media_dash_manifest_changed')
        by_key = {rep.key: rep for rep in manifest.representations}
        result = []
        for origin in self.origins:
            rep = by_key.get(origin.key)
            if rep is None or (rep.period_id, rep.adaptation_id, rep.representation_id) != (
                    origin.period_id, origin.adaptation_id, origin.representation_id):
                raise MediaCatalogError('media_dash_manifest_changed')
            result.append(rep)
        return tuple(result)
