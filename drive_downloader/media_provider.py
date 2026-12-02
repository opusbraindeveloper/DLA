"""Selected direct media through the existing safe writer and durable scheduler.

Constructed only from trusted local state. The registry accepts opaque media
references only when an immutable binding exists from atomic draft activation.
Every open resolves a fresh transfer URL; none is retained in the inventory.
"""
import hashlib
import json

from .errors import AppError
from .http_transport import validate_url
from .media_catalog import MediaCatalogError, MediaItem, MediaSelection
from .media_discovery import MediaDiscoveryError, MediaDiscoveryHTTPError, resolve_direct, resolve_hls
from .plans import DownloadItem, DownloadPlan
from .provider import ProviderTemporaryError
from .storage import safe_name


class DirectMediaProvider:
    provider_id = 'media'

    def __init__(self, source, catalog, selection, backend, client, *, cancel_event=None, allow_pair=False, allow_hls=False):
        self.page = validate_url(source)
        if not isinstance(catalog, MediaItem) or not isinstance(selection, MediaSelection):
            raise MediaCatalogError('media_selection_invalid')
        chosen = selection.resolve(catalog)
        if len(chosen) != 1 and not allow_pair:
            raise MediaCatalogError('media_merge_required')
        self.has_hls = any(fmt.delivery == 'hls' for fmt in chosen)
        self.segmented = len(chosen) == 1 and self.has_hls and allow_hls
        if any(fmt.delivery not in (('direct','hls') if allow_hls else ('direct',)) for fmt in chosen):
            raise MediaCatalogError('media_segmented_required')
        self.paired = len(chosen) == 2
        self.tracks = tuple(sorted(chosen, key=lambda fmt: not fmt.has_video))
        self.catalog, self.selection = catalog, selection
        self.backend, self.client, self.cancel_event = backend, client, cancel_event
        binding = json.dumps([self.page, selection.to_dict()], sort_keys=True, separators=(',', ':'))
        self.identity = hashlib.sha256(binding.encode()).hexdigest()
        self.source = 'media:' + self.identity
        self.retry_scope = hashlib.sha256(self.page.encode()).hexdigest()
        extension = 'mkv' if self.paired or self.segmented else chosen[0].extension
        self.name = safe_name(catalog.title[:180] + ('.' + extension if extension else ''))
        self.size = None if self.paired or self.segmented else chosen[0].size

    def parse(self, source):
        if source != self.source:
            raise AppError('provider_transfer_reference_invalid')
        return dict(id=self.identity, provider=self.provider_id, kind='file', resource_key=None)

    def _check(self, ident, resource_key):
        if ident != self.identity or resource_key is not None:
            raise AppError('provider_transfer_reference_invalid')

    def discover(self):
        return DownloadPlan(self.provider_id, self.identity, 'file', 'public',
                            (DownloadItem(self.identity, self.name, self.name, size=self.size),),
                            display_name=self.name)

    def list_folder(self, folder_id, resource_key=None):
        self._check(folder_id, resource_key)
        return dict(name=self.name, complete=True, warning=None, warning_diagnostic=None,
                    entries=[dict(id=self.identity, name=self.name, kind='file',
                                  size=self.size, md5=None, resource_key=None)])

    def open_file(self, file_id, resource_key=None, headers=None):
        self._check(file_id, resource_key)
        if self.paired or self.segmented:
            raise AppError('media_invalid')
        return self._open(headers)

    def _open(self, headers, format_id=None):
        if self.backend is None:
            raise AppError('media_unavailable')
        try:
            options = {'format_id': format_id} if format_id is not None else {}
            reference = resolve_direct(self.page, self.selection, backend_wheel=self.backend.wheel,
                                       interpreter=self.backend.interpreter, cancel_event=self.cancel_event, **options)
        except MediaDiscoveryError as exc:
            if isinstance(exc,MediaDiscoveryHTTPError) and exc.status in (429,500,502,503,504):
                raise ProviderTemporaryError(AppError('media_failed'),retry_after=max(30,exc.retry_after)) from None
            if exc.code == 'media_worker_timeout':
                raise ProviderTemporaryError(AppError('media_timeout'), retry_after=30) from None
            mapped = {'media_selection_source_changed': 'media_source_changed',
                      'media_selection_format_unavailable': 'media_format_missing',
                      'media_worker_cancelled': 'media_cancelled', 'media_drm_unsupported': 'media_drm_rejected'}
            raise AppError(mapped.get(exc.code, 'media_failed')) from None
        return reference.open(self.client, headers)

    def track_provider(self, format_id):
        owner = self
        if not self.paired or format_id not in self.selection.format_ids:
            raise AppError('media_invalid')
        class TrackProvider:
            def open_file(self, ident, resource_key=None, headers=None):
                if ident != format_id or resource_key is not None:
                    raise AppError('provider_transfer_reference_invalid')
                return owner._open(headers, format_id)
        return TrackProvider()


    def resolve_hls_plan(self, format_id=None):
        selected = [fmt for fmt in self.tracks if format_id is None or fmt.format_id == format_id]
        if len(selected) != 1 or selected[0].delivery != 'hls' or self.backend is None:
            raise AppError('media_unavailable')
        options = {'format_id':format_id} if format_id is not None else {}
        reference = resolve_hls(self.page,self.selection,**options,backend_wheel=self.backend.wheel,
            interpreter=self.backend.interpreter,cancel_event=self.cancel_event)
        return reference.load_plan(cancel_event=self.cancel_event,interpreter=self.backend.interpreter)
