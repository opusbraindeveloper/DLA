"""Reviewed page assets and the saved inventory used by the download queue."""
from collections import OrderedDict
import hashlib
import json
from threading import Lock
import uuid

from .errors import AppError
from .providers import DirectHTTPProvider


class GalleryReviews:
    def __init__(self):
        self.lock = Lock()
        self.reviews = OrderedDict()

    def remember(self, source, review):
        review_id = uuid.uuid4().hex
        assets = tuple((item['url'], item['name']) if item['kind'] != 'embed' else None
                       for item in review['items'])
        with self.lock:
            self.reviews[review_id] = (source, review['title'], assets)
            if len(self.reviews) > 4:
                self.reviews.popitem(last=False)
        return review_id

    def select(self, review_id, indices):
        with self.lock:
            review = self.reviews.get(review_id) if isinstance(review_id, str) else None
        if review is None:
            raise AppError('gallery_review_expired')
        source, title, assets = review
        if (not isinstance(indices, list) or not 1 <= len(indices) <= len(assets)
                or any(type(i) is not int or not 0 <= i < len(assets) or assets[i] is None for i in indices)
                or len(set(indices)) != len(indices)):
            raise AppError('selection_required')
        selected = [assets[i] for i in sorted(indices)]
        binding = json.dumps([source, sorted(url for url, _ in selected)], separators=(',', ':'))
        return hashlib.sha256(binding.encode()).hexdigest(), title, selected


class PageGalleryProvider:
    provider_id = 'page-gallery'

    def __init__(self, job, db):
        self.job = job
        self.db = db
        self.identity = job['source'].removeprefix('gallery:')

    def parse(self, source):
        return {'id': self.identity, 'provider': self.provider_id, 'kind': 'folder'}

    def list_folder(self, folder_id, resource_key=None):
        if folder_id != self.identity or resource_key is not None:
            raise AppError('provider_http_inventory_invalid')
        entries = self.db.rows("SELECT source_id AS id,name FROM gallery_assets WHERE job_id=? ORDER BY ordinal",
                               (self.job['id'],))
        return {'name': self.job['name'], 'complete': True, 'entries': entries}


class GalleryFileProvider(DirectHTTPProvider):
    accept_html = False
    unexpected_html_code = 'transfer_unexpected_html'
