import hashlib
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import unittest

from tests.legacy_storage import legacy_storage_source
from drive_downloader.engine import Engine
from drive_downloader.media_hls import HLSPlanError, parse_media_playlist
from drive_downloader.media_segment_store import SegmentInventory
from drive_downloader.media_segments import SegmentProvider
from drive_downloader.storage import Database
from tests import test_media_segments as segment_fixture


def plan(url='https://cdn.example/media?SECRET',duration='4'):
    return parse_media_playlist(('#EXTM3U\n#EXT-X-TARGETDURATION:4\n'
        '#EXT-X-MAP:URI="init.mp4?PRIVATE"\n#EXTINF:'+duration+',\n'+url+'\n'
        '#EXT-X-DISCONTINUITY\n#EXTINF:4,\n'+url+'\n#EXT-X-ENDLIST\n').encode(),
        'https://cdn.example/index.m3u8')


class SegmentInventoryTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory();self.addCleanup(self.temp.cleanup)
        self.root=Path(self.temp.name);self.db=Database(self.root/'jobs.db')
        self.db.execute("INSERT INTO files (id,job_id,source_id,path,path_key) VALUES (1,'job','source','final.mkv','final.mkv')")
        self.store=SegmentInventory(self.db)

    def tearDown(self):self.db.close()

    def test_atomic_private_inventory_deduplicates_resources_and_preserves_order(self):
        bound=self.store.bind(1,'video',plan())
        self.assertEqual(len(bound),2)
        order=self.db.rows('SELECT * FROM media_segment_order ORDER BY ordinal')
        self.assertEqual([r['discontinuity'] for r in order],[0,1])
        self.assertEqual(order[0]['resource_id'],order[1]['resource_id'])
        self.assertEqual(order[0]['initialization_id'],bound[0][0]['id'])
        dump='\n'.join(self.db.conn.iterdump())
        for private in ('SECRET','PRIVATE','cdn.example','https://'):self.assertNotIn(private,dump)
        self.assertEqual(self.db.rows('PRAGMA user_version')[0]['user_version'],7)
        backup=next(self.root.glob('jobs.db.pre-hls-*.bak'))
        with sqlite3.connect(backup) as db:
            self.assertEqual(db.execute('PRAGMA user_version').fetchone()[0],4)
            self.assertEqual(db.execute('SELECT count(*) FROM media_segments').fetchone()[0],0)

    def test_reopen_preserves_progress_and_original_ids(self):
        first=self.store.bind(1,'video',plan())
        self.db.execute("UPDATE media_segments SET bytes=12,prefix_hash='prefix',etag='validator' WHERE id=?",(first[1][0]['id'],))
        self.db.close();self.db=Database(self.root/'jobs.db');self.store=SegmentInventory(self.db)
        second=self.store.bind(1,'video',plan())
        self.assertEqual([r[0]['id'] for r in first],[r[0]['id'] for r in second])
        self.assertEqual(second[1][0]['bytes'],12)
        self.assertEqual(second[1][0]['prefix_hash'],'prefix')

    def test_changed_url_or_timeline_retains_existing_progress(self):
        rows=self.store.bind(1,'video',plan())
        self.db.execute('UPDATE media_segments SET bytes=12 WHERE id=?',(rows[1][0]['id'],))
        for changed in (plan(url='https://cdn.example/media?ROTATED'),plan(duration='3')):
            with self.assertRaisesRegex(HLSPlanError,'hls_plan_changed'):self.store.bind(1,'video',changed)
        self.assertEqual(self.db.rows('SELECT bytes FROM media_segments WHERE id=?',(rows[1][0]['id'],))[0]['bytes'],12)

    def test_failed_insert_rolls_back_inventory_and_schema(self):
        self.db.execute("CREATE TRIGGER reject_segment BEFORE INSERT ON media_segments BEGIN SELECT RAISE(ABORT,'fixture'); END")
        with self.assertRaises(sqlite3.IntegrityError):self.store.bind(1,'video',plan())
        for table in ('media_segment_plans','media_segments','media_segment_order'):
            self.assertEqual(self.db.rows('SELECT * FROM '+table),[])
        self.assertEqual(self.db.rows('PRAGMA user_version')[0]['user_version'],4)

    def test_corrupt_inventory_cannot_redirect_reuse(self):
        self.store.bind(1,'video',plan())
        self.db.execute("UPDATE media_segments SET path='other.bin' WHERE ordinal=0")
        with self.assertRaisesRegex(HLSPlanError,'hls_inventory_incomplete'):self.store.bind(1,'video',plan())

    def test_missing_parent_and_distinct_tracks(self):
        with self.assertRaises(HLSPlanError):self.store.bind(2,'video',plan())
        first=self.store.bind(1,'video',plan());second=self.store.bind(1,'audio',plan())
        self.assertTrue(set(r[0]['id'] for r in first).isdisjoint(r[0]['id'] for r in second))
        self.assertNotEqual(first[0][0]['path'],second[0][0]['path'])

    def test_previous_schema6_engine_rejects_new_inventory(self):
        self.store.bind(1,'video',plan())
        source=legacy_storage_source('6421ea7')
        previous=self.root/'previous.py';previous.write_text(source)
        self.db.close()
        code="ns={'__package__':'drive_downloader'};exec(compile(open(%r).read(),'previous','exec'),ns);ns['Database'](%r)"%(str(previous),str(self.root/'jobs.db'))
        try:result=subprocess.run([sys.executable,'-c',code],capture_output=True,text=True)
        finally:self.db=Database(self.root/'jobs.db')
        self.assertNotEqual(result.returncode,0)
        self.assertIn('Base de datos de una versión posterior',result.stderr)

    def test_reference_refresh_budget_is_bounded_and_reset_by_progress(self):
        self.assertTrue(self.store.claim_reference_refresh(1))
        self.assertTrue(self.store.claim_reference_refresh(1))
        self.assertFalse(self.store.claim_reference_refresh(1))
        self.assertTrue(self.store.claim_reference_refresh(2))
        self.store.reset_reference_refresh(1)
        self.assertTrue(self.store.claim_reference_refresh(1))
        self.assertEqual(self.db.rows('SELECT failures FROM media_hls_refresh WHERE file_id=2')[0]['failures'],1)

    def test_refresh_is_atomic_and_preserves_progress(self):
        first=self.store.bind(1,'video',plan())
        self.db.execute("UPDATE media_segments SET bytes=12,prefix_hash='prefix' WHERE id=?",(first[1][0]['id'],))
        calls=[]
        def verify(row,resource):calls.append(row['id']);return '"new"'
        updated=self.store.revalidate(1,'video',plan(url='https://cdn.example/media?NEW'),verify)
        self.assertEqual(len(calls),2)
        self.assertEqual(updated[1][0]['bytes'],12)
        self.assertEqual(updated[1][0]['etag'],'"new"')
        self.assertNotIn('?NEW','\n'.join(self.db.conn.iterdump()))

    def test_failed_refresh_keeps_old_binding(self):
        self.store.bind(1,'video',plan())
        before=self.db.rows('SELECT * FROM media_segment_plans')
        def verify(row,resource):raise HLSPlanError('hls_resource_changed')
        with self.assertRaises(HLSPlanError):self.store.revalidate(1,'video',plan(url='https://cdn.example/other'),verify)
        self.assertEqual(self.db.rows('SELECT * FROM media_segment_plans'),before)
        self.store.bind(1,'video',plan())

    def test_concurrent_progress_cannot_be_overwritten_by_refresh(self):
        self.store.bind(1,'video',plan())
        def verify(row,resource):
            self.db.execute('UPDATE media_segments SET bytes=bytes+1 WHERE id=?',(row['id'],))
            return '"new"'
        with self.assertRaisesRegex(HLSPlanError,'hls_inventory_changed'):
            self.store.revalidate(1,'video',plan(url='https://cdn.example/other'),verify)
        self.assertEqual([r['bytes'] for r in self.db.rows('SELECT bytes FROM media_segments')],[1,1])


class InventoryWriterTests(unittest.TestCase):
    def setUp(self):segment_fixture.SegmentWriterTests.setUp(self)
    def tearDown(self):segment_fixture.SegmentWriterTests.tearDown(self)

    def test_private_table_uses_shared_writer_and_recovers_completed_resource(self):
        from drive_downloader.media_hls import HLSPlan,HLSSegment,HLSResource
        from decimal import Decimal
        resource=HLSResource('http://127.0.0.1/media?SECRET',300,500)
        selected=HLSPlan(4,(HLSSegment(0,Decimal(4),resource,None,0),))
        store=SegmentInventory(self.engine.db)
        row,reference=store.bind(self.row['id'],'video',selected)[0]
        adapter=self.provider.open_file.__self__
        segment=SegmentProvider(row['source_id'],reference,adapter.client)
        self.engine.db.execute("UPDATE jobs SET state='running' WHERE id=?",(self.job['id'],))
        self.engine.active[self.row['id']]={}
        self.engine._transfer(self.engine.get(self.job['id']),row,provider=segment,
                              table='media_segments',activity_id=self.row['id'])
        self.assertEqual((Path(self.job['destination'])/row['path']).read_bytes(),self.payload[300:800])
        self.assertEqual(self.engine.db.rows('SELECT state FROM files')[0]['state'],'pending')
        self.engine.close();self.engine=Engine(self.root/'jobs.db',self.provider)
        row,reference=SegmentInventory(self.engine.db).bind(self.row['id'],'video',selected)[0]
        self.engine.db.execute("UPDATE jobs SET state='running' WHERE id=?",(self.job['id'],))
        self.engine.active[self.row['id']]={}
        self.engine._transfer(self.engine.get(self.job['id']),row,provider=segment,
                              table='media_segments',activity_id=self.row['id'])
        self.assertEqual(len(self.seen),1)
        self.assertEqual(row['local_hash'],hashlib.sha256(self.payload[300:800]).hexdigest())
        self.engine.active.clear()
