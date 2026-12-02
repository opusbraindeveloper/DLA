from dataclasses import replace
from fractions import Fraction
import hashlib
import json
import os
import select
import signal
import subprocess
import sys
from pathlib import Path
import unittest

from drive_downloader.engine import Engine, Interrupted
from drive_downloader.media_dash import DASHPlan, DASHResource, DASHSegment, DASHPlanError
from drive_downloader.media_dash_timeline import TimelineSegment
from drive_downloader.media_dash_fetch import DASHLoadedPlans, DASHIndexIdentity
from drive_downloader.media_dash_segments import DASHSourceChanged
from drive_downloader.media_dash_store import DASHInventory
from drive_downloader.media_segments import SegmentReferenceExpired
from tests import test_media_segments as fixture

URL='http://127.0.0.1/media?SECRET'

def make_loaded(payload_size,etag,url=URL):
    resource=DASHResource(url,300,500)
    timing=TimelineSegment(1,0,1,1,Fraction(0),Fraction(1),Fraction(0),Fraction(1))
    plan=DASHPlan((0,0,0),(DASHSegment(timing,resource,None),))
    index=DASHIndexIdentity(DASHResource(url,0,20),url,payload_size,etag,'b'*64)
    return DASHLoadedPlans((plan,),(index,),'a'*64)


class DASHWriterTests(unittest.TestCase):
    def setUp(self):
        fixture.SegmentWriterTests.setUp(self)
        underlying=self.provider.open_file.__self__.client
        owner=self
        class Client:
            pause=False
            def open(inner,url,headers=None):
                response=underlying.open(url,headers=headers)
                response.url=url
                if inner.pause:
                    original=response.iter_content
                    def chunks(chunk_size=8192):
                        for n,chunk in enumerate(original(128)):
                            if n==1:owner.engine.db.execute("UPDATE jobs SET state='paused' WHERE id=?",(owner.job['id'],))
                            yield chunk
                    response.iter_content=chunks
                return response
        self.client=Client()
        self.loaded=make_loaded(len(self.payload),self.etag)

    def tearDown(self):fixture.SegmentWriterTests.tearDown(self)

    def run_track(self):
        self.engine.db.execute("UPDATE jobs SET state='running' WHERE id=?",(self.job['id'],))
        self.engine.active[self.row['id']]={}
        try:return self.engine._download_dash_track(self.engine.get(self.job['id']),self.row,self.loaded,'video',self.client)
        finally:self.engine.active.clear()

    def test_full_transfer_and_reopen_do_not_redownload_completed_bytes(self):
        bound=self.run_track();row=bound[0][0]
        final=Path(self.job['destination'])/row['path']
        self.assertEqual(final.read_bytes(),self.payload[300:800])
        self.assertEqual(row['local_hash'],hashlib.sha256(self.payload[300:800]).hexdigest())
        self.assertFalse((Path(self.job['destination'])/'segment.bin').exists())
        self.engine.close();self.engine=Engine(self.root/'jobs.db',self.provider)
        self.run_track();self.assertEqual(len(self.seen),1)
        self.assertEqual(self.engine.db.rows('SELECT state FROM files')[0]['state'],'pending')

    def test_real_pause_then_reopen_resumes_same_inode_and_exact_suffix(self):
        self.client.pause=True
        with self.assertRaises(Interrupted):self.run_track()
        saved=DASHInventory(self.engine.db).bind(self.row['id'],'video',self.loaded)[0][0]
        self.assertEqual(saved['bytes'],128)
        part=Path(self.job['destination'])/Path(saved['path']).parent/f'.gdd-{saved["id"]}.part'
        inode=part.stat().st_ino
        self.assertEqual(part.read_bytes(),self.payload[300:428])
        self.engine.close();self.engine=Engine(self.root/'jobs.db',self.provider);self.client.pause=False
        bound=self.run_track();final=Path(self.job['destination'])/bound[0][0]['path']
        self.assertEqual(self.seen[-1]['Range'],'bytes=428-799')
        self.assertEqual(self.seen[-1]['If-Match'],self.etag)
        self.assertEqual(final.read_bytes(),self.payload[300:800])
        self.assertEqual(final.stat().st_ino,inode)

    def test_changed_source_keeps_saved_partial_and_never_publishes(self):
        self.client.pause=True
        with self.assertRaises(Interrupted):self.run_track()
        saved=DASHInventory(self.engine.db).bind(self.row['id'],'video',self.loaded)[0][0]
        part=Path(self.job['destination'])/Path(saved['path']).parent/f'.gdd-{saved["id"]}.part'
        before=part.read_bytes();self.client.pause=False;self.etag='"changed"'
        with self.assertRaises(DASHSourceChanged):self.run_track()
        self.assertEqual(part.read_bytes(),before)
        self.assertFalse((Path(self.job['destination'])/saved['path']).exists())

    def pause_segment(self):
        self.client.pause = True
        with self.assertRaises(Interrupted):
            self.run_track()
        self.client.pause = False
        saved = DASHInventory(self.engine.db).bind(self.row['id'], 'video', self.loaded)[0][0]
        part = Path(self.job['destination']) / Path(saved['path']).parent / f'.gdd-{saved["id"]}.part'
        self.assertEqual(saved['bytes'], 128)
        return saved, part

    def test_expired_indexed_url_renews_and_resumes_after_verifying_prefix(self):
        saved, part = self.pause_segment()
        inode = part.stat().st_ino
        self.expired_paths.add('/media?SECRET')
        with self.assertRaises(SegmentReferenceExpired):
            self.run_track()
        self.etag = '"renewed"'
        renewed = URL.replace('?SECRET', '?RENEWED_SECRET')
        self.loaded = make_loaded(len(self.payload), self.etag, renewed)
        row = self.run_track()[0][0]
        self.assertEqual(row['id'], saved['id'])
        self.assertEqual(self.request_paths[-3:], ['/media?SECRET', '/media?RENEWED_SECRET', '/media?RENEWED_SECRET'])
        self.assertEqual([r['Range'] for r in self.seen[-2:]], ['bytes=300-799', 'bytes=428-799'])
        self.assertTrue(all(r['If-Match'] == self.etag for r in self.seen[-2:]))
        final = Path(self.job['destination']) / row['path']
        self.assertEqual(final.stat().st_ino, inode)
        self.assertEqual(final.read_bytes(), self.payload[300:800])
        self.assertNotIn('SECRET', '\n'.join(self.engine.db.conn.iterdump()))

    def test_refresh_with_different_prefix_leaves_old_binding_and_bytes(self):
        saved, part = self.pause_segment()
        original = self.loaded
        old_bytes = part.read_bytes()
        self.payload = bytes([23]) * len(self.payload)
        self.etag = '"renewed"'
        self.loaded = make_loaded(len(self.payload), self.etag, URL.replace('?SECRET', '?RENEWED'))
        with self.assertRaisesRegex(DASHPlanError, 'dash_resource_changed'):
            self.run_track()
        self.assertEqual(part.read_bytes(), old_bytes)
        self.assertEqual(DASHInventory(self.engine.db).bind(self.row['id'], 'video', original)[0][0], saved)

    def test_refresh_verifies_completed_resource_without_rewriting_it(self):
        old = self.run_track()[0][0]
        final = Path(self.job['destination']) / old['path']
        identity = final.stat()
        self.etag = '"renewed"'
        self.loaded = make_loaded(len(self.payload), self.etag, URL.replace('?SECRET', '?RENEWED'))
        row = self.run_track()[0][0]
        self.assertEqual(row['id'], old['id'])
        self.assertEqual(row['local_hash'], old['local_hash'])
        self.assertEqual(final.stat().st_ino, identity.st_ino)
        self.assertEqual(final.stat().st_mtime_ns, identity.st_mtime_ns)
        self.assertEqual(self.request_paths, ['/media?SECRET', '/media?RENEWED'])

    def test_nonindexed_refresh_without_strong_validator_restarts_whole_segment(self):
        self.loaded = replace(self.loaded, indices=())
        saved, _ = self.pause_segment()
        self.etag = None
        self.loaded = replace(make_loaded(len(self.payload), None, URL.replace('?SECRET', '?RENEWED')), indices=())
        row = self.run_track()[0][0]
        self.assertEqual(row['id'], saved['id'])
        self.assertEqual([r['Range'] for r in self.seen[-2:]], ['bytes=300-799', 'bytes=300-799'])
        self.assertNotIn('If-Range', self.seen[-1])
        self.assertEqual((Path(self.job['destination']) / row['path']).read_bytes(), self.payload[300:800])

    def test_nonindexed_resume_rejects_changed_validator_after_revalidation(self):
        self.loaded = replace(self.loaded, indices=())
        _, part = self.pause_segment()
        before = part.read_bytes()
        underlying = self.client.open

        def change(url, headers=None):
            if headers.get('If-Range'):
                self.etag = '"changed-after-proof"'
            return underlying(url, headers)

        self.client.open = change
        with self.assertRaisesRegex(DASHPlanError, 'dash_resource_changed'):
            self.run_track()
        self.assertEqual(part.read_bytes(), before)
        self.assertEqual(self.seen[-1]['If-Match'], '"v1"')

    def test_missing_strong_index_validator_rejected_before_fetch_or_binding(self):
        self.loaded=replace(self.loaded,indices=(replace(self.loaded.indices[0],etag=None),))
        with self.assertRaisesRegex(DASHPlanError,'dash_index_validator_required'):self.run_track()
        self.assertEqual(self.seen,[])
        self.assertEqual(self.engine.db.rows("SELECT name FROM sqlite_master WHERE name='media_dash_plans'"),[])

    def test_paused_job_cannot_create_an_inventory(self):
        self.engine.db.execute("UPDATE jobs SET state='paused' WHERE id=?",(self.job['id'],))
        with self.assertRaises(Interrupted):
            self.engine._download_dash_track(self.engine.get(self.job['id']),self.row,self.loaded,'video',self.client)
        self.assertEqual(self.seen,[])
        self.assertEqual(self.engine.db.rows("SELECT name FROM sqlite_master WHERE name='media_dash_plans'"),[])

    def test_nonindexed_plan_uses_same_writer_and_keeps_periods(self):
        self.loaded=replace(self.loaded,indices=(),plans=(self.loaded.plans[0],
            replace(self.loaded.plans[0],representation_key=(1,0,0))))
        bound=self.run_track()
        self.assertEqual(len(bound),1)
        self.assertEqual(len(self.seen),1)
        self.assertEqual((Path(self.job['destination'])/bound[0][0]['path']).read_bytes(),self.payload[300:800])
        self.assertEqual(len(self.loaded.plans),2)

    def _sigkill_recovery(self,tail=False):
        self.engine.close()
        process=subprocess.Popen([sys.executable,'-m','tests.dash_crash_worker'],stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,stderr=subprocess.PIPE,text=True)
        try:
            process.stdin.write(json.dumps({'root':str(self.root),'job_id':self.job['id'],
                'file_id':self.row['id'],'port':self.server.server_port,'payload_size':len(self.payload),'tail':tail})+'\n')
            process.stdin.flush()
            ready,_,_=select.select([process.stdout],[],[],15)
            self.assertTrue(ready,'Writer did not reach checkpoint')
            line=process.stdout.readline()
            self.assertTrue(line,'Writer exited before checkpoint')
            self.assertEqual(json.loads(line),{'checkpoint':128})
            os.kill(process.pid,signal.SIGKILL)
            process.wait(timeout=5);self.assertEqual(process.returncode,-signal.SIGKILL)
        finally:
            if process.poll() is None:process.kill();process.wait(timeout=5)
            process.stdin.close();process.stdout.close();process.stderr.close()
            self.engine=Engine(self.root/'jobs.db',self.provider)
        saved=DASHInventory(self.engine.db).bind(self.row['id'],'video',self.loaded)[0][0]
        self.assertEqual(saved['bytes'],128)
        part=Path(self.job['destination'])/Path(saved['path']).parent/f'.gdd-{saved["id"]}.part'
        inode=part.stat().st_ino
        self.assertEqual(part.read_bytes(),self.payload[300:556 if tail else 428])
        bound=self.run_track()
        self.assertEqual(self.seen[-1]['Range'],'bytes=428-799')
        final=Path(self.job['destination'])/bound[0][0]['path']
        self.assertEqual(final.stat().st_ino,inode)
        self.assertEqual(final.read_bytes(),self.payload[300:800])

    def test_sigkill_reopens_durable_checkpoint_without_pause_cleanup(self):
        self._sigkill_recovery()

    def test_sigkill_discards_only_uncommitted_tail_and_resumes_checkpoint(self):
        self._sigkill_recovery(tail=True)
