"""Persistent media previews and user choices; drafts never enter the scheduler.

The original page URL is private local state needed for rediscovery. Extracted
transfer URLs/cookies/headers are absent from the catalog and selection models.
"""
import hashlib
import json
import re
import time
import uuid

from .http_transport import validate_url
from .media_catalog import MediaCatalogError, MediaItem, MediaSelection


class MediaDraftError(ValueError):
    def __init__(self, code):
        self.code = code
        super().__init__(code)


YOUTUBE_PREVIEW_ID = '0' * 32


class MediaDraftStore:
    def __init__(self, database):
        self.db = database
        # Additive and inert: older engines can ignore previews without changing
        # any transfer semantics. Actual media job activation needs its own gate.
        self.db.execute("""CREATE TABLE IF NOT EXISTS media_drafts (
            id TEXT PRIMARY KEY, source TEXT NOT NULL, catalog TEXT NOT NULL,
            selection TEXT, revision INTEGER NOT NULL, created REAL NOT NULL,
            updated REAL NOT NULL)""")

    @staticmethod
    def _key(value):
        if not isinstance(value, str) or not re.fullmatch('[0-9a-f]{32}', value):
            raise MediaDraftError('media_draft_invalid')
        return value

    @staticmethod
    def _revision(value):
        if type(value) is not int or not 1 <= value <= 2**53 - 1:
            raise MediaDraftError('media_draft_revision_invalid')

    @staticmethod
    def _encode(model, kind):
        if not isinstance(model, kind):
            raise MediaDraftError('media_draft_model_invalid')
        encoded = json.dumps(model.to_dict(), ensure_ascii=False, allow_nan=False)
        if len(encoded.encode()) > 1024 * 1024:
            raise MediaDraftError('media_draft_catalog_limit')
        return encoded

    @staticmethod
    def _row(connection, key, revision=None):
        row = connection.execute('SELECT * FROM media_drafts WHERE id=?', (key,)).fetchone()
        if row is None:
            raise MediaDraftError('media_draft_not_found')
        if revision is not None and row['revision'] != revision:
            raise MediaDraftError('media_draft_conflict')
        return row

    @staticmethod
    def _public(row):
        try:
            item = MediaItem.from_dict(json.loads(row['catalog']))
            selection = None if row['selection'] is None else MediaSelection.from_dict(json.loads(row['selection']))
        except (ValueError, TypeError, RecursionError):
            raise MediaDraftError('media_draft_corrupt') from None
        status, diagnostic = 'awaiting_selection', None
        if selection is not None:
            try:
                selection.resolve(item)
                status = 'selected'
            except MediaCatalogError as exc:
                status, diagnostic = 'needs_review', exc.code
        return dict(id=row['id'], revision=row['revision'], created=row['created'], updated=row['updated'],
                    source_fingerprint=hashlib.sha256(row['source'].encode()).hexdigest(),
                    catalog=item.to_dict(), selection=None if selection is None else selection.to_dict(),
                    status=status, diagnostic_code=diagnostic)

    def create(self, source, item):
        source = validate_url(source)
        catalog = self._encode(item, MediaItem)
        key, now = uuid.uuid4().hex, time.time()
        with self.db.transaction() as connection:
            if connection.execute('SELECT count(*) FROM media_drafts').fetchone()[0] >= 100:
                raise MediaDraftError('media_draft_limit')
            connection.execute('INSERT INTO media_drafts VALUES(?,?,?,?,?,?,?)',
                               (key, source, catalog, None, 1, now, now))
            return self._public(self._row(connection, key))

    def replace_youtube_preview(self, source, item):
        source = validate_url(source)
        catalog = self._encode(item, MediaItem)
        now = time.time()
        with self.db.transaction() as connection:
            connection.execute(
                '''INSERT INTO media_drafts VALUES(?,?,?,?,?,?,?)
                   ON CONFLICT(id) DO UPDATE SET source=excluded.source, catalog=excluded.catalog,
                       selection=NULL, revision=media_drafts.revision+1, updated=excluded.updated''',
                (YOUTUBE_PREVIEW_ID, source, catalog, None, 1, now, now),
            )
            return self._public(self._row(connection, YOUTUBE_PREVIEW_ID))

    def get(self, key):
        key = self._key(key)
        with self.db.mutex:
            return self._public(self._row(self.db.conn, key))

    def list(self):
        with self.db.mutex:
            rows = self.db.conn.execute('SELECT * FROM media_drafts ORDER BY updated DESC,id LIMIT 100')
            # The overview omits large format catalogs and private source URLs.
            return [{name: public[name] for name in ('id', 'revision', 'updated', 'status', 'diagnostic_code')}
                    | {'title': public['catalog']['title']} for public in map(self._public, rows)]

    def source_for_rediscovery(self, key):
        """Internal only; never serialize this return value in a public manifest."""
        key = self._key(key)
        with self.db.mutex:
            return self._row(self.db.conn, key)['source']

    def refresh(self, key, item, *, expected_revision):
        key = self._key(key)
        self._revision(expected_revision)
        catalog = self._encode(item, MediaItem)
        with self.db.transaction() as connection:
            self._row(connection, key, expected_revision)
            # Preserve the user's old choice even when it becomes unavailable.
            # _public then reports needs_review; no silent fallback to best.
            connection.execute('UPDATE media_drafts SET catalog=?,revision=revision+1,updated=? WHERE id=?',
                               (catalog, time.time(), key))
            return self._public(self._row(connection, key))

    def select(self, key, selection, *, expected_revision):
        key = self._key(key)
        self._revision(expected_revision)
        encoded = self._encode(selection, MediaSelection)
        with self.db.transaction() as connection:
            row = self._row(connection, key, expected_revision)
            public = self._public(row)
            selection.resolve(MediaItem.from_dict(public['catalog']))
            connection.execute('UPDATE media_drafts SET selection=?,revision=revision+1,updated=? WHERE id=?',
                               (encoded, time.time(), key))
            return self._public(self._row(connection, key))

    def remove(self, key, *, expected_revision):
        key = self._key(key)
        self._revision(expected_revision)
        with self.db.transaction() as connection:
            self._row(connection, key, expected_revision)
            connection.execute('DELETE FROM media_drafts WHERE id=?', (key,))
