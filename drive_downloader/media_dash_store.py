"""Exact private DASH recovery bindings, sharing the durable resource rows.

Persist URL digests, index identity and exact numeric timeline data. The
shared resource rows retain HTTP validators for conditional continuation.
Reopening requires freshly resolved plans. Changed references can adopt
checkpoints only after byte and layout revalidation.
"""
from fractions import Fraction
import hashlib
import json
import re
import time

from .http_transport import validate_url
from .media_catalog import identifier
from .media_dash import DASHPlan, DASHPlanError, DASHResource, DASHSegment, MAX_INTEGER
from .media_dash_timeline import TimelineSegment
from .media_dash_fetch import DASHLoadedPlans, DASHIndexIdentity
from .media_segment_store import SegmentInventory
from .media_dash_fetch_worker import _strong_etag


MAX_DASH_REMOTE_TRANSFER_BYTES = 128 * 1024 * 1024
MAX_DASH_REMOTE_ASSEMBLY_BYTES = 2 * MAX_DASH_REMOTE_TRANSFER_BYTES


def _json(value):
    return json.dumps(value,separators=(',',':'),ensure_ascii=True)


def _hash(value):
    return hashlib.sha256(_json(value).encode()).hexdigest()


def _integer(value, minimum=0):
    if type(value) is not int or not minimum <= value <= MAX_INTEGER:
        raise DASHPlanError('dash_inventory_invalid')
    return value


def _fraction(value):
    if type(value) is not Fraction or abs(value.numerator)>MAX_INTEGER or value.denominator>MAX_INTEGER:
        raise DASHPlanError('dash_inventory_invalid')
    return [value.numerator,value.denominator]


def _resource(resource):
    if not isinstance(resource,DASHResource):raise DASHPlanError('dash_inventory_invalid')
    url=validate_url(resource.url)
    if (resource.offset is None)!=(resource.length is None):raise DASHPlanError('dash_inventory_invalid')
    if resource.offset is not None:
        _integer(resource.offset);_integer(resource.length,1)
        if resource.offset+resource.length>MAX_INTEGER:raise DASHPlanError('dash_inventory_invalid')
    return _hash([url,resource.offset,resource.length])


def _digest(value):
    if not isinstance(value,str) or not re.fullmatch('[0-9a-f]{64}',value):
        raise DASHPlanError('dash_inventory_invalid')
    return value


def layout(loaded):
    if not isinstance(loaded,DASHLoadedPlans) or not 0<len(loaded.plans)<=128:
        raise DASHPlanError('dash_inventory_invalid')
    _digest(loaded.manifest_sha256)
    if len(loaded.indices)>128:raise DASHPlanError('dash_inventory_limit')
    resources=[];positions={};periods=[];count=0;url_bytes=0
    def register(r):
        nonlocal url_bytes
        digest=_resource(r)
        if r not in positions:
            url_bytes+=len(r.url.encode())
            if len(resources)>=20000 or url_bytes>8*1024*1024:raise DASHPlanError('dash_inventory_limit')
            positions[r]=len(resources);resources.append(r)
        return positions[r]
    previous=-1
    for plan in loaded.plans:
        if not isinstance(plan,DASHPlan) or type(plan.nominal_timing) is not bool:
            raise DASHPlanError('dash_inventory_invalid')
        key=plan.representation_key
        if type(key) is not tuple or len(key)!=3:raise DASHPlanError('dash_inventory_invalid')
        for v in key:_integer(v)
        if key[0]<=previous:raise DASHPlanError('dash_inventory_invalid')
        previous=key[0]
        if plan.index_reference_id is not None:_integer(plan.index_reference_id)
        order=[]
        for segment in plan.segments:
            count+=1
            if count>10000:raise DASHPlanError('dash_inventory_limit')
            if not isinstance(segment,DASHSegment) or not isinstance(segment.timing,TimelineSegment):
                raise DASHPlanError('dash_inventory_invalid')
            t=segment.timing
            timing=[_integer(t.number),_integer(t.sample_time),_integer(t.duration,1),_integer(t.timescale,1)]
            timing += [_fraction(v) for v in (t.presentation_start,t.presentation_end,t.visible_start,t.visible_end)]
            if not t.presentation_start<=t.visible_start<t.visible_end<=t.presentation_end:
                raise DASHPlanError('dash_inventory_invalid')
            if t.presentation_end-t.presentation_start != Fraction(t.duration,t.timescale):
                raise DASHPlanError('dash_inventory_invalid')
            if segment.starts_with_sap is not None and type(segment.starts_with_sap) is not bool:
                raise DASHPlanError('dash_inventory_invalid')
            for v in (segment.sap_type,segment.sap_delta_time):
                if v is not None:_integer(v)
            init=register(segment.initialization) if segment.initialization is not None else None
            media=register(segment.resource)
            order.append([timing,media,init,segment.starts_with_sap,segment.sap_type,segment.sap_delta_time])
        if not order:raise DASHPlanError('dash_inventory_invalid')
        periods.append([key,plan.nominal_timing,plan.index_reference_id,order])
    identities=[]
    for index in loaded.indices:
        if not isinstance(index,DASHIndexIdentity):raise DASHPlanError('dash_inventory_invalid')
        _resource(index.requested)
        if (index.requested.offset is None or index.requested.length is None
                or index.requested.offset+index.requested.length>_integer(index.total,1)
                or (index.etag is not None and _strong_etag(index.etag)!=index.etag)):
            raise DASHPlanError('dash_inventory_invalid')
        identities.append([_resource(index.requested),_hash(validate_url(index.final_url)),
                           _integer(index.total,1),_hash(index.etag),_digest(index.body_sha256)])
    payload=_json([1,loaded.manifest_sha256,[_resource(r) for r in resources],periods,identities])
    if len(payload)>8*1024*1024:raise DASHPlanError('dash_inventory_limit')
    return resources,payload,hashlib.sha256(payload.encode()).hexdigest()


class DASHInventory:
    def __init__(self,database):
        self.db=database
        SegmentInventory(database)  # Shared writer/receipt tables; no second transfer engine.

    def bind(self,file_id,track_key,loaded):
        key,directory=self._address(file_id,track_key)
        resources,payload,fingerprint=layout(loaded)
        with self.db.mutex:
            if not self.db.rows('SELECT id FROM files WHERE id=?',(file_id,)):
                raise DASHPlanError('dash_inventory_binding_invalid')
            exists=self.db.rows("SELECT name FROM sqlite_master WHERE type='table' AND name='media_dash_plans'")
            old=self.db.rows('SELECT * FROM media_dash_plans WHERE file_id=? AND track_key=?',(file_id,key)) if exists else []
            if old and (old[0]['fingerprint']!=fingerprint or old[0]['layout']!=payload):
                raise DASHPlanError('dash_plan_changed')
            if not old:
                version=self.db.rows('PRAGMA user_version')[0]['user_version']
                if version<9:
                    self.db.backup(self.db.path.with_name(self.db.path.name+f'.pre-dash-v{version}-{time.time_ns()}.bak'))
                with self.db.transaction() as c:
                    c.execute('CREATE TABLE IF NOT EXISTS media_dash_plans (file_id INTEGER NOT NULL,track_key TEXT NOT NULL,fingerprint TEXT NOT NULL,layout TEXT NOT NULL,PRIMARY KEY(file_id,track_key))')
                    c.execute(f'PRAGMA user_version={max(version,9)}')
                    c.execute('INSERT INTO media_dash_plans VALUES (?,?,?,?)',(file_id,key,fingerprint,payload))
                    start=c.execute('SELECT coalesce(min(id),0)-1 FROM media_segments').fetchone()[0]
                    for ordinal,r in enumerate(resources):
                        c.execute('INSERT INTO media_segments (id,file_id,track_key,ordinal,source_id,path,size,resource_digest,range_offset) VALUES (?,?,?,?,?,?,?,?,?)',
                            (start-ordinal,file_id,key,ordinal,str(ordinal),f'{directory}/resource-{ordinal}',r.length,_resource(r),r.offset))
            rows=self._rows(file_id,key)
            self._validate_rows(rows, resources, directory, [_resource(r) for r in resources])
            return tuple(zip(rows,resources))

    @staticmethod
    def _address(file_id, track_key):
        if type(file_id) is not int or file_id <= 0:
            raise DASHPlanError('dash_inventory_binding_invalid')
        identifier(track_key)
        digest = hashlib.sha256(track_key.encode()).hexdigest()
        return 'dash:' + digest, f'.gdd-dash-{file_id}/{digest}'

    def _rows(self, file_id, key):
        return self.db.rows('SELECT * FROM media_segments WHERE file_id=? AND track_key=? ORDER BY ordinal',
                            (file_id, key))

    @staticmethod
    def _validate_rows(rows, resources, directory, digests):
        if len(rows) != len(resources) or len(digests) != len(resources):
            raise DASHPlanError('dash_inventory_incomplete')
        for ordinal, (row, resource, digest) in enumerate(zip(rows, resources, digests)):
            if (row['ordinal'] != ordinal or row['source_id'] != str(ordinal) or
                    row['path'] != f'{directory}/resource-{ordinal}' or
                    row['resource_digest'] != digest or row['range_offset'] != resource.offset or
                    (resource.length is not None and row['size'] != resource.length)):
                raise DASHPlanError('dash_inventory_incomplete')

    def revalidate(self, file_id, track_key, loaded, verifier, check):
        """Adopt fresh references only with the same layout and verified checkpoints."""
        key, directory = self._address(file_id, track_key)
        resources, payload, fingerprint = layout(loaded)
        query = 'SELECT * FROM media_dash_plans WHERE file_id=? AND track_key=?'
        with self.db.mutex:
            old = self.db.rows(query, (file_id, key))
            rows = self._rows(file_id, key)
        if not old:
            raise DASHPlanError('dash_plan_changed')
        previous = old[0]['layout']
        try:
            schema, _, digests, periods, indices = json.loads(previous)
            _, _, refreshed_digests, refreshed_periods, refreshed_indices = json.loads(payload)
            index_content = [(entry[2], entry[4]) for entry in indices]
            refreshed_content = [(entry[2], entry[4]) for entry in refreshed_indices]
            for digest in digests:
                _digest(digest)
        except (DASHPlanError, TypeError, ValueError, IndexError, KeyError, RecursionError):
            raise DASHPlanError('dash_inventory_incomplete') from None
        if (schema != 1 or hashlib.sha256(previous.encode()).hexdigest() != old[0]['fingerprint']
                or periods != refreshed_periods or index_content != refreshed_content):
            raise DASHPlanError('dash_plan_changed')
        self._validate_rows(rows, resources, directory, digests)
        validators = []
        for row, resource in zip(rows, resources):
            check()
            validators.append(_strong_etag(verifier(row, resource)))
        with self.db.transaction() as connection:
            check()
            if self.db.rows(query, (file_id, key)) != old or self._rows(file_id, key) != rows:
                raise DASHPlanError('dash_inventory_changed')
            for row, digest, validator in zip(rows, refreshed_digests, validators):
                connection.execute('UPDATE media_segments SET resource_digest=?,etag=? WHERE id=?',
                                   (digest, validator, row['id']))
            connection.execute('UPDATE media_dash_plans SET layout=?,fingerprint=? WHERE file_id=? AND track_key=?',
                               (payload, fingerprint, file_id, key))
        return self.bind(file_id, track_key, loaded)
