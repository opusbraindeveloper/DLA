from dataclasses import replace
from fractions import Fraction
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import unittest

from tests.legacy_storage import legacy_storage_source
from drive_downloader.storage import Database
from drive_downloader.media_dash import DASHResource,DASHSegment,DASHPlan,DASHPlanError
from drive_downloader.media_dash_timeline import TimelineSegment
from drive_downloader.media_dash_fetch import DASHLoadedPlans,DASHIndexIdentity
from drive_downloader.media_dash_store import DASHInventory,layout
from drive_downloader.media_segment_store import SegmentInventory
from tests.test_media_segment_store import plan as hls_plan

URL='https://cdn.example/source?SECRET'

def loaded():
    init=DASHResource(URL,0,10);media=DASHResource(URL,20,30)
    timing=TimelineSegment(1,0,1,3,Fraction(0),Fraction(1,3),Fraction(0),Fraction(1,3))
    first=DASHPlan((0,0,0),(DASHSegment(timing,media,init,True,1,0),))
    second=replace(first,representation_key=(1,0,0),segments=(replace(first.segments[0],
        timing=replace(timing,presentation_start=Fraction(1,3),presentation_end=Fraction(2,3),
                       visible_start=Fraction(1,3),visible_end=Fraction(1,2))),))
    index=DASHIndexIdentity(DASHResource(URL,10,10),URL,50,'"PRIVATE"','b'*64)
    return DASHLoadedPlans((first,second),(index,),'a'*64)

class DASHInventoryTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory();self.addCleanup(self.temp.cleanup)
        self.root=Path(self.temp.name);self.db=Database(self.root/'jobs.db')
        self.db.execute("INSERT INTO files (id,job_id,source_id,path,path_key) VALUES (1,'job','source','final.mkv','final.mkv')")
        self.store=DASHInventory(self.db)
    def tearDown(self):self.db.close()

    def test_exact_timing_private_dedup_and_backup(self):
        bound=self.store.bind(1,'video',loaded());self.assertEqual(len(bound),2)
        payload=self.db.rows('SELECT layout FROM media_dash_plans')[0]['layout']
        self.assertIn('[1,3]',payload);self.assertIn('[1,2]',payload)
        dump='\n'.join(self.db.conn.iterdump())
        for value in ['SECRET','PRIVATE','cdn.example','https://']:self.assertNotIn(value,dump)
        self.assertEqual(self.db.rows('PRAGMA user_version')[0]['user_version'],9)
        with sqlite3.connect(next(self.root.glob('jobs.db.pre-dash-*.bak'))) as old:
            self.assertEqual(old.execute('PRAGMA user_version').fetchone()[0],4)
            self.assertEqual(old.execute('SELECT count(*) FROM media_segments').fetchone()[0],0)

    def test_reopen_keeps_ids_and_progress(self):
        first=self.store.bind(1,'video',loaded())
        self.db.execute("UPDATE media_segments SET bytes=12,prefix_hash='prefix',state='pending' WHERE id=?",(first[1][0]['id'],))
        self.db.close();self.db=Database(self.root/'jobs.db');self.store=DASHInventory(self.db)
        second=self.store.bind(1,'video',loaded())
        self.assertEqual([r[0]['id'] for r in first],[r[0]['id'] for r in second])
        self.assertEqual(second[1][0]['bytes'],12);self.assertEqual(second[1][0]['prefix_hash'],'prefix')

    def test_changed_timeline_or_source_preserves_old_progress(self):
        data=loaded();rows=self.store.bind(1,'video',data)
        self.db.execute('UPDATE media_segments SET bytes=12 WHERE id=?',(rows[1][0]['id'],))
        before=list(self.db.conn.iterdump())
        changed=[replace(data,manifest_sha256='c'*64),
                 replace(data,indices=(replace(data.indices[0],etag='"new"'),)),
                 replace(data,plans=(replace(data.plans[0],nominal_timing=True),data.plans[1]))]
        for item in changed:
            with self.assertRaisesRegex(DASHPlanError,'dash_plan_changed'):self.store.bind(1,'video',item)
            self.assertEqual(list(self.db.conn.iterdump()),before)

    def test_refresh_rejects_changed_index_bytes_without_requesting_segments(self):
        data = loaded()
        self.store.bind(1, 'video', data)
        changed = replace(data, indices=(replace(data.indices[0], body_sha256='d' * 64),))
        with self.assertRaisesRegex(DASHPlanError, 'dash_plan_changed'):
            self.store.revalidate(1, 'video', changed,
                                  lambda *_: self.fail('changed index must not fetch resources'), lambda: None)
        self.store.bind(1, 'video', data)

    def test_refresh_cannot_replace_new_concurrent_checkpoint(self):
        data = loaded()
        rows = self.store.bind(1, 'video', data)
        changed = replace(data, manifest_sha256='c' * 64)

        def verify(row, _):
            if row['id'] == rows[0][0]['id']:
                self.db.execute('UPDATE media_segments SET bytes=5 WHERE id=?', (row['id'],))
            return None

        with self.assertRaisesRegex(DASHPlanError, 'dash_inventory_changed'):
            self.store.revalidate(1, 'video', changed, verify, lambda: None)
        current = self.store.bind(1, 'video', data)
        self.assertEqual(current[0][0]['bytes'], 5)

    def test_failed_insert_rolls_back_schema_and_binding(self):
        self.db.execute("CREATE TRIGGER reject_dash BEFORE INSERT ON media_segments BEGIN SELECT RAISE(ABORT,'fixture'); END")
        with self.assertRaises(sqlite3.IntegrityError):self.store.bind(1,'video',loaded())
        self.assertEqual(self.db.rows('PRAGMA user_version')[0]['user_version'],4)
        self.assertEqual(self.db.rows('SELECT * FROM media_segments'),[])
        self.assertEqual(self.db.rows("SELECT name FROM sqlite_master WHERE name='media_dash_plans'"),[])

    def test_hls_and_dash_ids_and_tracks_do_not_collide(self):
        a=SegmentInventory(self.db).bind(1,'video',hls_plan())
        b=self.store.bind(1,'video',loaded())
        self.assertFalse(set(r[0]['id'] for r in a)&set(r[0]['id'] for r in b))
        self.assertNotEqual(a[0][0]['track_key'],b[0][0]['track_key'])
        SegmentInventory(self.db).bind(1,'video',hls_plan())
        self.assertEqual(self.db.rows('PRAGMA user_version')[0]['user_version'],9)

    def test_tampered_resource_or_layout_rejected(self):
        bound=self.store.bind(1,'video',loaded())
        self.db.execute("UPDATE media_segments SET path='other' WHERE id=?",(bound[0][0]['id'],))
        with self.assertRaisesRegex(DASHPlanError,'dash_inventory_incomplete'):self.store.bind(1,'video',loaded())
        self.db.execute("UPDATE media_dash_plans SET layout='{}'")
        with self.assertRaisesRegex(DASHPlanError,'dash_plan_changed'):self.store.bind(1,'video',loaded())

    def test_malformed_hash_or_nonexact_timing_rejected(self):
        data=loaded();first=data.plans[0];segment=first.segments[0]
        for item in [replace(data,manifest_sha256='SECRET'),replace(data,indices=(replace(data.indices[0],body_sha256='PRIVATE'),)),
                     replace(data,plans=(replace(first,segments=(replace(segment,timing=replace(segment.timing,visible_end=.3)),)),))]:
            with self.assertRaises(DASHPlanError):layout(item)
        self.assertEqual(self.db.rows('SELECT * FROM media_segments'),[])

    def test_previous_engine_rejects_schema9_and_backup_is_usable(self):
        self.store.bind(1,'video',loaded())
        source=legacy_storage_source('f165d02')
        old=self.root/'old.py';old.write_text(source)
        code="ns={'__package__':'drive_downloader'};exec(compile(open(%r).read(),'old','exec'),ns);ns['Database'](%r)"%(str(old),str(self.root/'jobs.db'))
        self.db.close()
        try:result=subprocess.run([sys.executable,'-c',code],capture_output=True,text=True)
        finally:self.db=Database(self.root/'jobs.db')
        self.assertNotEqual(result.returncode,0)
        self.assertIn('Base de datos de una versión posterior',result.stderr)
        backup=next(self.root.glob('jobs.db.pre-dash-*.bak'))
        old_db=Database(backup)
        try:self.assertEqual(old_db.rows('SELECT id FROM files'),[{'id':1}])
        finally:old_db.close()
