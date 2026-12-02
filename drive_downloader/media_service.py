"""Authenticated API-facing coordinator; backend configuration is local and trusted."""
from dataclasses import dataclass
from contextlib import contextmanager
from functools import wraps
from pathlib import Path
import threading

from .errors import AppError
from .http_transport import HTTPPolicyError
from .media_catalog import MediaCatalogError, MediaSelection
from .media_discovery import MediaDiscoveryError, discover
from .media_drafts import MediaDraftError


@dataclass(frozen=True)
class MediaBackend:
    wheel: Path
    interpreter: str | None = None


def translated(method):
    @wraps(method)
    def call(*args, **kwargs):
        try:
            return method(*args, **kwargs)
        except (MediaDraftError, MediaCatalogError, MediaDiscoveryError, HTTPPolicyError) as exc:
            code = getattr(exc, 'code', None)
            mapped = {'media_draft_conflict': 'media_conflict', 'media_draft_not_found': 'media_draft_missing',
                      'media_draft_limit': 'media_limit', 'media_selection_source_changed': 'media_source_changed',
                      'media_selection_format_unavailable': 'media_format_missing', 'media_drm_unsupported': 'media_drm_rejected',
                      'media_worker_cancelled': 'media_cancelled', 'media_worker_timeout': 'media_timeout',
                      'media_collection_requires_expansion': 'media_collection_pending'}
            default = 'media_invalid' if isinstance(exc, (MediaCatalogError, HTTPPolicyError, MediaDraftError)) else 'media_failed'
            raise AppError(mapped.get(code, default)) from None
    return call


class MediaService:
    def __init__(self, store, stop_event, backend=None, dash_video_evidence=()):
        if backend is not None and not isinstance(backend, MediaBackend):
            raise ValueError('Trusted MediaBackend configuration required')
        self.store, self.stop, self.backend = store, stop_event, backend
        self._lock = threading.Lock()
        self._store_lock = threading.RLock()
        self._thumbnails = {}
        self._control_lock = threading.Lock()
        self._cancel = threading.Event()
        self._closed = False
        self.activation = None
        self.merge_backend = None
        self.dash_remote = False
        self.dash_video_gate = None
        if dash_video_evidence:
            if backend is None:
                raise ValueError('DASH video evidence requires MediaBackend')
            from .media_dash_activation import DASHVideoGate
            self.dash_video_gate = DASHVideoGate(dash_video_evidence)

    def configure_remote_dash(self):
        from .media_dash_activation import RemoteDASHVideoGate
        self.dash_video_gate = RemoteDASHVideoGate(self.backend, self.merge_backend)
        self.dash_remote = True

    def capabilities(self):
        return {'discovery': self.backend is not None and not self._closed and not self.stop.is_set(),
                'transfers': self.backend is not None and self.activation is not None and not self._closed and not self.stop.is_set(),
                'merging': self.merge_backend is not None and self.backend is not None and not self._closed and not self.stop.is_set(),
                'hls_continuous': self.merge_backend is not None and self.backend is not None and not self._closed and not self.stop.is_set(),
                'hls_pairs': self.merge_backend is not None and self.backend is not None and not self._closed and not self.stop.is_set(),
                'dash': self.dash_video_gate is not None and not self._closed and not self.stop.is_set(),
                'collections': False, 'busy': self._lock.locked()}

    def is_set(self):
        """Combined stop/cancel event passed only to the supervised worker."""
        return self.stop.is_set() or self._cancel.is_set() or self._closed

    def _check_open(self):
        if self._closed or self.stop.is_set():
            raise AppError('media_stopped')

    def _store_call(self, method, *args, **kwargs):
        with self._store_lock:
            self._check_open()
            return method(*args, **kwargs)

    def _begin_dash_operation(self):
        with self._control_lock:
            self._check_open()
            if not self._lock.acquire(blocking=False):
                raise AppError('media_busy')
            self._cancel.clear()

    def _end_dash_operation(self):
        self._lock.release()

    @contextmanager
    def _dash_commit_boundary(self):
        """Linearize the short DASH commit/ack decision against cancellation."""
        with self._control_lock:
            self._check_open()
            if self._cancel.is_set():
                raise AppError('media_cancelled')
            yield

    def _discover_and_save(self, source, save):
        self._check_open()
        if self.backend is None:
            raise AppError('media_unavailable')
        with self._control_lock:
            self._check_open()
            if not self._lock.acquire(blocking=False):
                raise AppError('media_busy')
            self._cancel.clear()
        try:
            self._check_open()
            item = discover(source, backend_wheel=self.backend.wheel,
                            interpreter=self.backend.interpreter, cancel_event=self)
            if self.is_set():
                raise AppError('media_cancelled')
            with self._store_lock:
                result = self._store_call(save, item)
                self._thumbnails.pop(result['id'], None)
                if item.thumbnail:
                    self._thumbnails[result['id']] = item.thumbnail
                return result
        finally:
            self._lock.release()

    @translated
    def preview(self, source, *, youtube_only=False):
        self._check_open()
        if youtube_only:
            return self._discover_and_save(source, lambda item: self.store.replace_youtube_preview(source, item))
        if len(self._store_call(self.store.list)) >= 100:
            raise AppError('media_limit')
        return self._discover_and_save(source, lambda item: self.store.create(source, item))

    @translated
    def refresh(self, key, expected_revision):
        self._check_open()
        self.store._revision(expected_revision)
        current = self._store_call(self.store.get, key)
        if current['revision'] != expected_revision:
            raise AppError('media_conflict')
        source = self._store_call(self.store.source_for_rediscovery, key)
        return self._discover_and_save(source, lambda item: self.store.refresh(key, item, expected_revision=expected_revision))

    @translated
    def select(self, key, selection, expected_revision):
        self._check_open()
        return self._store_call(self.store.select, key, MediaSelection.from_dict(selection), expected_revision=expected_revision)

    @translated
    def list(self):
        self._check_open()
        return self._store_call(self.store.list)

    @translated
    def get(self, key):
        self._check_open()
        return self._store_call(self.store.get, key)

    @translated
    def dash_video_capability(self, key, expected_revision):
        self._check_open()
        self.store._revision(expected_revision)
        self._begin_dash_operation()
        try:
            with self._store_lock:
                current = self.store.get(key)
                if current['revision'] != expected_revision:
                    raise AppError('media_conflict')
                if current['status'] != 'selected' or self.dash_video_gate is None:
                    raise AppError('media_dash_video_unsupported')
                from .media_catalog import MediaItem
                catalog = MediaItem.from_dict(current['catalog'])
                selection = MediaSelection.from_dict(current['selection'])
                options = ({'source': self.store.source_for_rediscovery(key)}
                           if self.dash_remote else {})
            return self.dash_video_gate.issue(
                current['id'], expected_revision, catalog, selection, self, **options)
        finally:
            self._end_dash_operation()

    def validate_dash_activation(self, key, revision, token, catalog, selection, *, source=None):
        if self.dash_video_gate is None:
            raise AppError('media_dash_video_unsupported')
        return self.dash_video_gate.validate(
            token, key, revision, catalog, selection, self,
            **({'source': source} if self.dash_remote else {}))

    @translated
    def remove(self, key, expected_revision):
        self._check_open()
        with self._store_lock:
            self._store_call(self.store.remove, key, expected_revision=expected_revision)
            self._thumbnails.pop(key, None)
        return {'removed': True}

    def thumbnail(self, key):
        with self._store_lock:
            return self._thumbnails.get(key)

    def cancel(self):
        with self._control_lock:
            active = self._lock.locked()
            self._cancel.set()
            return {'cancellation_requested': active}

    def close(self):
        with self._control_lock:
            self._closed = True
            self._cancel.set()
        # Wait for the bounded child and any final store write before DB close.
        with self._lock:
            with self._store_lock:
                if self.dash_video_gate is not None:
                    self.dash_video_gate.close()
