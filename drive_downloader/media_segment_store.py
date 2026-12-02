"""Atomic private HLS inventory; URL material is retained only in memory.

Exact URL digests make bind strict. Explicit revalidation may adopt refreshed
URLs only after checking saved bytes and the unchanged timeline; failed checks
leave the old binding and partials untouched.
"""
import hashlib
import json
import time
from decimal import Decimal

from .http_transport import validate_url
from .media_catalog import identifier
from .media_hls import HLSPlan, HLSSegment, HLSResource, HLSPlanError, MAX_SEGMENTS, MAX_INTEGER


class SegmentInventory:
    def __init__(self, database):
        self.db = database
        with database.transaction() as c:
            c.execute('''CREATE TABLE IF NOT EXISTS media_segment_plans (
                file_id INTEGER NOT NULL, track_key TEXT NOT NULL, fingerprint TEXT NOT NULL,
                PRIMARY KEY(file_id,track_key))''')
            c.execute('''CREATE TABLE IF NOT EXISTS media_segments (
                id INTEGER PRIMARY KEY CHECK(id<0), file_id INTEGER NOT NULL,
                track_key TEXT NOT NULL, ordinal INTEGER NOT NULL, source_id TEXT NOT NULL,
                path TEXT NOT NULL, size INTEGER, md5 TEXT, bytes INTEGER NOT NULL DEFAULT 0,
                etag TEXT, prefix_hash TEXT, local_hash TEXT, verification TEXT,
                remote_modified TEXT, error TEXT, state TEXT NOT NULL DEFAULT 'pending',
                resource_digest TEXT NOT NULL, range_offset INTEGER,
                UNIQUE(file_id,track_key,ordinal))''')
            c.execute('''CREATE TABLE IF NOT EXISTS media_segment_receipts (
                resource_id INTEGER PRIMARY KEY, device INTEGER NOT NULL, inode INTEGER NOT NULL,
                size INTEGER NOT NULL, mtime_ns INTEGER NOT NULL, ctime_ns INTEGER NOT NULL,
                sha256 TEXT NOT NULL)''')
            c.execute('''CREATE TABLE IF NOT EXISTS media_segment_order (
                file_id INTEGER NOT NULL, track_key TEXT NOT NULL, ordinal INTEGER NOT NULL,
                sequence INTEGER NOT NULL, duration TEXT NOT NULL, discontinuity INTEGER NOT NULL,
                resource_id INTEGER NOT NULL, initialization_id INTEGER,
                PRIMARY KEY(file_id,track_key,ordinal))''')

    def claim_reference_refresh(self, file_id):
        """At most two refreshes without completing a new resource, across restarts."""
        with self.db.transaction() as c:
            c.execute('CREATE TABLE IF NOT EXISTS media_hls_refresh (file_id INTEGER PRIMARY KEY, failures INTEGER NOT NULL)')
            row=c.execute('SELECT failures FROM media_hls_refresh WHERE file_id=?',(file_id,)).fetchone()
            failures=row[0] if row else 0
            if failures>=2:return False
            c.execute('INSERT INTO media_hls_refresh(file_id,failures) VALUES(?,1) '
                      'ON CONFLICT(file_id) DO UPDATE SET failures=failures+1',(file_id,))
            return True

    def reset_reference_refresh(self, file_id):
        with self.db.transaction() as c:
            if c.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='media_hls_refresh'").fetchone():
                c.execute('DELETE FROM media_hls_refresh WHERE file_id=?',(file_id,))

    @staticmethod
    def _layout(plan):
        if (not isinstance(plan,HLSPlan) or type(plan.target_duration) is not int
                or not 0 < plan.target_duration <= MAX_INTEGER
                or not 0 < len(plan.segments) <= MAX_SEGMENTS):
            raise HLSPlanError('hls_invalid_plan')
        resources, indexes, order = [], {}, []
        def register(resource):
            if not isinstance(resource,HLSResource):
                raise HLSPlanError('hls_invalid_plan')
            url = validate_url(resource.url)
            if (resource.offset is None) != (resource.length is None):
                raise HLSPlanError('hls_invalid_plan')
            if resource.length is not None and (type(resource.offset) is not int
                    or type(resource.length) is not int or resource.offset < 0
                    or resource.length <= 0 or resource.offset + resource.length > MAX_INTEGER):
                raise HLSPlanError('hls_invalid_plan')
            key = (url,resource.offset,resource.length)
            if key not in indexes:
                indexes[key] = len(resources)
                resources.append(HLSResource(*key))
            return indexes[key]
        for segment in plan.segments:
            if (not isinstance(segment,HLSSegment) or type(segment.sequence) is not int or not 0 <= segment.sequence <= MAX_INTEGER
                    or type(segment.discontinuity) is not int or not 0 <= segment.discontinuity <= MAX_INTEGER
                    or not isinstance(segment.duration,Decimal) or not segment.duration.is_finite()
                    or not 0 < segment.duration <= MAX_INTEGER):
                raise HLSPlanError('hls_invalid_plan')
            if order and (segment.sequence!=order[-1][0]+1 or segment.discontinuity<order[-1][2]):
                raise HLSPlanError('hls_invalid_plan')
            init = register(segment.initialization) if segment.initialization is not None else None
            media = register(segment.resource)
            order.append([segment.sequence,str(segment.duration.normalize()),segment.discontinuity,media,init])
        descriptors = [[r.url,r.offset,r.length] for r in resources]
        payload = json.dumps([plan.target_duration,descriptors,order],separators=(',',':')).encode()
        return resources,order,hashlib.sha256(payload).hexdigest()

    def bind(self, file_id, track_key, plan):
        """Commit once; return persisted rows paired with ephemeral resources."""
        if type(file_id) is not int or file_id <= 0:
            raise HLSPlanError('hls_invalid_binding')
        identifier(track_key)
        resources, order, fingerprint = self._layout(plan)
        with self.db.mutex:
            if not self.db.rows('SELECT id FROM files WHERE id=?',(file_id,)):
                raise HLSPlanError('hls_invalid_binding')
            old = self.db.rows('SELECT fingerprint FROM media_segment_plans WHERE file_id=? AND track_key=?',
                               (file_id,track_key))
            if old:
                if old[0]['fingerprint'] != fingerprint:
                    raise HLSPlanError('hls_plan_changed')
            else:
                version = self.db.rows('PRAGMA user_version')[0]['user_version']
                if version < 7:
                    self.db.backup(self.db.path.with_name(self.db.path.name+f'.pre-hls-v{version}-{time.time_ns()}.bak'))
                with self.db.transaction() as c:
                    c.execute(f'PRAGMA user_version={max(version,7)}')
                    c.execute('INSERT INTO media_segment_plans VALUES (?,?,?)',(file_id,track_key,fingerprint))
                    next_id = c.execute('SELECT coalesce(min(id),0)-1 FROM media_segments').fetchone()[0]
                    ids = []
                    directory = f'.gdd-hls-{file_id}/' + hashlib.sha256(track_key.encode()).hexdigest()
                    for ordinal,resource in enumerate(resources):
                        ident = next_id-ordinal;ids.append(ident)
                        digest = hashlib.sha256(json.dumps([resource.url,resource.offset,resource.length],separators=(',',':')).encode()).hexdigest()
                        c.execute('INSERT INTO media_segments '
                            '(id,file_id,track_key,ordinal,source_id,path,size,resource_digest,range_offset) VALUES (?,?,?,?,?,?,?,?,?)',
                            (ident,file_id,track_key,ordinal,str(ordinal),f'{directory}/resource-{ordinal}',
                             resource.length,digest,resource.offset))
                    for ordinal,(sequence,duration,discontinuity,media,init) in enumerate(order):
                        c.execute('INSERT INTO media_segment_order VALUES (?,?,?,?,?,?,?,?)',
                            (file_id,track_key,ordinal,sequence,duration,discontinuity,ids[media],
                             ids[init] if init is not None else None))
            rows = self.db.rows('SELECT * FROM media_segments WHERE file_id=? AND track_key=? ORDER BY ordinal',
                                (file_id,track_key))
            if len(rows) != len(resources):
                raise HLSPlanError('hls_inventory_incomplete')
            directory = f'.gdd-hls-{file_id}/' + hashlib.sha256(track_key.encode()).hexdigest()
            for ordinal,(row,resource) in enumerate(zip(rows,resources)):
                digest = hashlib.sha256(json.dumps([resource.url,resource.offset,resource.length],separators=(',',':')).encode()).hexdigest()
                if (row['ordinal'] != ordinal or row['source_id'] != str(ordinal)
                        or row['path'] != f'{directory}/resource-{ordinal}'
                        or row['resource_digest'] != digest or row['range_offset'] != resource.offset
                        or (resource.length is not None and row['size'] != resource.length)):
                    raise HLSPlanError('hls_inventory_incomplete')
            saved_order = self.db.rows('SELECT sequence,duration,discontinuity,resource_id,initialization_id '
                'FROM media_segment_order WHERE file_id=? AND track_key=? ORDER BY ordinal',(file_id,track_key))
            expected_order = [dict(sequence=seq,duration=duration,discontinuity=disc,
                resource_id=rows[media]['id'],initialization_id=rows[init]['id'] if init is not None else None)
                for seq,duration,disc,media,init in order]
            if saved_order != expected_order:
                raise HLSPlanError('hls_inventory_incomplete')
            return tuple(zip(rows,resources))


    def revalidate(self, file_id, track_key, plan, verifier):
        """Adopt refreshed URLs only after saved bytes and timeline agree.

        Network checks run without a DB transaction. The commit compares the
        original snapshots so concurrent progress cannot be silently replaced.
        """
        resources,order,fingerprint=self._layout(plan)
        with self.db.mutex:
            old=self.db.rows('SELECT * FROM media_segment_plans WHERE file_id=? AND track_key=?',(file_id,track_key))
            rows=self.db.rows('SELECT * FROM media_segments WHERE file_id=? AND track_key=? ORDER BY ordinal',(file_id,track_key))
            saved_order=self.db.rows('SELECT sequence,duration,discontinuity,resource_id,initialization_id '
                'FROM media_segment_order WHERE file_id=? AND track_key=? ORDER BY ordinal',(file_id,track_key))
        if not old or len(rows)!=len(resources):raise HLSPlanError('hls_plan_changed')
        expected_order=[dict(sequence=seq,duration=duration,discontinuity=disc,
            resource_id=rows[media]['id'],initialization_id=rows[init]['id'] if init is not None else None)
            for seq,duration,disc,media,init in order]
        if saved_order!=expected_order:raise HLSPlanError('hls_plan_changed')
        directory=f'.gdd-hls-{file_id}/'+hashlib.sha256(track_key.encode()).hexdigest()
        for ordinal,(row,resource) in enumerate(zip(rows,resources)):
            if (row['ordinal']!=ordinal or row['source_id']!=str(ordinal)
                    or row['path']!=f'{directory}/resource-{ordinal}'
                    or row['range_offset']!=resource.offset
                    or (resource.length is not None and row['size']!=resource.length)):
                raise HLSPlanError('hls_plan_changed')
        validators=[verifier(row,resource) for row,resource in zip(rows,resources)]
        with self.db.transaction() as c:
            current=[dict(row) for row in c.execute('SELECT * FROM media_segments WHERE file_id=? AND track_key=? ORDER BY ordinal',(file_id,track_key))]
            current_plan=[dict(row) for row in c.execute('SELECT * FROM media_segment_plans WHERE file_id=? AND track_key=?',(file_id,track_key))]
            current_order=[dict(row) for row in c.execute('SELECT sequence,duration,discontinuity,resource_id,initialization_id '
                'FROM media_segment_order WHERE file_id=? AND track_key=? ORDER BY ordinal',(file_id,track_key))]
            if current!=rows or current_plan!=old or current_order!=saved_order:
                raise HLSPlanError('hls_inventory_changed')
            for row,resource,etag in zip(rows,resources,validators):
                digest=hashlib.sha256(json.dumps([resource.url,resource.offset,resource.length],separators=(',',':')).encode()).hexdigest()
                c.execute('UPDATE media_segments SET resource_digest=?,etag=? WHERE id=?',(digest,etag,row['id']))
            c.execute('UPDATE media_segment_plans SET fingerprint=? WHERE file_id=? AND track_key=?',(fingerprint,file_id,track_key))
        return self.bind(file_id,track_key,plan)
