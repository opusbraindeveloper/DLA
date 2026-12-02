import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import threading
import unittest
from unittest.mock import patch
from urllib.parse import urlsplit

from drive_downloader.engine import Engine
from drive_downloader.errors import AppError
from drive_downloader.http_transport import PinnedHTTPClient
from drive_downloader.media_catalog import MediaItem,MediaSelection
from drive_downloader.media_hls import parse_media_playlist
from drive_downloader.media_merge import MergeBackend,probe_tracks
from drive_downloader.media_service import MediaBackend
from drive_downloader.providers import ProviderRegistry
from tests.test_engine import TransferServer,wait_for


@unittest.skipUnless(shutil.which('ffmpeg') and shutil.which('ffprobe'),'Local FFmpeg fixture dependency absent')
class HLSJobTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory();self.addCleanup(self.temp.cleanup)
        self.root=Path(self.temp.name);self.server=TransferServer()
        self.thread=threading.Thread(target=self.server.serve_forever,daemon=True);self.thread.start()
        pinned=PinnedHTTPClient(allow_private=True,allowed_ports=(self.server.server_port,))
        class FixtureClient:
            def open(inner,url,headers=None):
                parsed=urlsplit(url)
                self.assertEqual(parsed.netloc,'127.0.0.1')
                return pinned.open(f'http://127.0.0.1:{self.server.server_port}/file?id='+parsed.path[1:],headers=headers)
        self.client=FixtureClient()
        self.backend=MergeBackend(Path(shutil.which('ffmpeg')),Path(shutil.which('ffprobe')))
        self.engine=self.open_engine()
        self.mock=patch('drive_downloader.media_provider.DirectMediaProvider.resolve_hls_plan',side_effect=lambda:self.plan)
        self.resolve=self.mock.start();self.addCleanup(self.mock.stop)

    def open_engine(self):
        return Engine(self.root/'jobs.db',ProviderRegistry(http_client=self.client),
            media_backend=MediaBackend(Path('/trusted/backend.whl')),media_merge_backend=self.backend)

    def tearDown(self):
        self.engine.close();self.server.shutdown();self.server.server_close();self.thread.join(3)

    def prepare(self,kind='mpegts'):
        media=self.root/'media';media.mkdir()
        subprocess.run([str(self.backend.ffmpeg),'-hide_banner','-loglevel','error',
            '-f','lavfi','-i','color=c=blue:s=32x24:r=4','-f','lavfi','-i',
            'sine=frequency=400:sample_rate=8000','-t','4','-c:v','libx264','-g','4','-c:a','aac',
            '-f','hls','-hls_time','1','-hls_list_size','0','-hls_segment_type',kind,str(media/'index.m3u8')],
            check=True,capture_output=True,timeout=20)
        self.plan=parse_media_playlist((media/'index.m3u8').read_bytes(),'http://127.0.0.1/index.m3u8?SECRET')
        for path in media.iterdir():self.server.payloads[path.name]=path.read_bytes()
        catalog=MediaItem.from_extractor({'extractor_key':'Generic','id':'hls','title':'HLS sample','formats':[
            {'format_id':'hls','ext':'mp4','protocol':'m3u8_native','vcodec':'h264','acodec':'aac'}]})
        selection=MediaSelection('Generic','hls','original',('hls',))
        draft=self.engine.media_drafts.create('https://page.example/hls',catalog)
        self.draft=self.engine.media_drafts.select(draft['id'],selection,expected_revision=1)

    def activate(self):return self.engine.activate_media(self.draft['id'],self.draft['revision'],str(self.root))
    def start(self,job):self.engine.start();self.engine.action(job['id'],'start')

    def assert_complete(self,job,frames=16):
        wait_for(lambda:self.engine.get(job['id'])['state']=='completed')
        wait_for(lambda:not self.engine.active)
        row=self.engine.db.rows('SELECT * FROM files')[0]
        final=Path(job['destination'])/row['path']
        self.assertEqual(hashlib.sha256(final.read_bytes()).hexdigest(),row['local_hash'])
        self.assertEqual(row['verification'],'local-assembly')
        fd=os.open(final,os.O_RDONLY)
        try:self.assertEqual(probe_tracks(self.backend,fd),[('video','h264'),('audio','aac')])
        finally:os.close(fd)
        result=json.loads(subprocess.check_output([str(self.backend.ffprobe),'-v','error','-count_frames',
            '-select_streams','v:0','-show_entries','stream=nb_read_frames','-of','json',str(final)]))
        self.assertEqual(result['streams'][0]['nb_read_frames'],str(frames))
        return final

    def test_two_track_assembly_contexts_are_isolated_and_never_publish(self):
        from contextlib import ExitStack
        from drive_downloader.storage import SafeRoot
        self.prepare()
        job=self.activate()
        self.engine.db.execute("UPDATE jobs SET state='running' WHERE id=?",(job['id'],))
        file=self.engine.db.rows('SELECT * FROM files WHERE job_id=?',(job['id'],))[0]
        self.engine.active[file['id']]={'job_id':job['id']}
        provider=type('FixtureProvider',(),{'client':self.client})()
        cancel=threading.Event()
        all_bindings=[]
        for key in ('video-fixture','audio-fixture'):
            all_bindings.append(self.engine._download_hls_track(job,file,provider,self.plan,key,cancel))
        first,second=all_bindings
        self.assertTrue({row['id'] for row,_ in first}.isdisjoint(row['id'] for row,_ in second))
        paths=[Path(job['destination'])/row['path'] for bindings in all_bindings for row,_ in bindings]
        identities=[(p.stat().st_ino,hashlib.sha256(p.read_bytes()).hexdigest()) for p in paths]
        output_paths=[]
        with SafeRoot(job['destination'],(job['device'],job['inode'])) as root:
            with self.assertRaisesRegex(RuntimeError,'abort after both tracks'):
                with ExitStack() as stack:
                    for bindings in all_bindings:
                        sizes={ref:row['size'] for row,ref in bindings}
                        expected=sum(sizes[s.resource] for s in self.plan.segments)
                        capacity=os.fstatvfs(root.fd)
                        _,name,fd,result=stack.enter_context(self.engine._assembled_hls_track(
                            job,file,root,self.plan,bindings,sizes,expected,
                            capacity.f_bavail*capacity.f_frsize,cancel))
                        self.assertEqual(os.fstat(fd).st_size,result['bytes'])
                        output_paths.append(Path(job['destination'])/name)
                    self.assertNotEqual(output_paths[0],output_paths[1])
                    self.assertTrue(all(path.exists() for path in output_paths))
                    self.assertFalse((Path(job['destination'])/file['path']).exists())
                    raise RuntimeError('abort after both tracks')
        self.assertTrue(all(not path.exists() for path in output_paths))
        self.assertEqual(identities,[(p.stat().st_ino,hashlib.sha256(p.read_bytes()).hexdigest()) for p in paths])
        self.assertEqual(self.engine.db.rows('SELECT state FROM files WHERE id=?',(file['id'],))[0]['state'],'pending')
        self.assertEqual(len(self.engine.db.rows('SELECT * FROM media_segment_receipts')),len(paths))
        # Same fixture media in both inventories intentionally tests ownership,
        # not valid video/audio pairing (which is still gated in the provider).

    def test_ts_queue_to_atomic_output_and_cleanup(self):
        self.prepare();job=self.activate()
        self.assertEqual(job['state'],'ready');self.assertFalse(self.server.requests_seen)
        self.assertEqual(self.engine.db.rows('PRAGMA user_version')[0]['user_version'],7)
        self.start(job);self.assert_complete(job)
        self.assertEqual(len(self.engine.download_plan(job['id']).items),1)
        self.assertFalse(list(Path(job['destination']).glob('.gdd-*')))
        with self.engine.db.mutex:self.assertNotIn('127.0.0.1','\n'.join(self.engine.db.conn.iterdump()))

    def test_fmp4_queue_to_atomic_output(self):
        self.prepare('fmp4');job=self.activate();self.start(job);self.assert_complete(job)
        self.assertEqual(sum(ident=='init.mp4' for ident,_ in self.server.requests_seen),1)
        self.assertFalse(list(Path(job['destination']).glob('.gdd-*')))

    def test_ts_discontinuity_queue_completes_without_resource_leftovers(self):
        from dataclasses import replace
        self.prepare()
        self.plan=replace(self.plan,segments=tuple(replace(segment,discontinuity=int(i>=2))
                          for i,segment in enumerate(self.plan.segments)))
        job=self.activate();self.start(job);final=self.assert_complete(job)
        self.assertFalse(list(Path(job['destination']).glob('.gdd-*')))
        decoded=subprocess.run([str(self.backend.ffmpeg),'-v','error','-xerror','-i',str(final),
            '-f','null','-'],capture_output=True,timeout=15)
        self.assertEqual(decoded.returncode,0,decoded.stderr.decode())

    def test_fmp4_changed_init_and_reset_timestamps_preserve_frame_order(self):
        self.check_changed_initialization(1)

    def test_fmp4_changed_init_without_discontinuity_preserves_frame_order(self):
        self.check_changed_initialization(0)

    def check_changed_initialization(self,discontinuity):
        from dataclasses import replace
        self.prepare('fmp4')
        media=self.root/'second';media.mkdir()
        subprocess.run([str(self.backend.ffmpeg),'-v','error','-f','lavfi','-i',
            'color=c=red:s=32x24:r=4','-f','lavfi','-i','sine=frequency=800:sample_rate=8000',
            '-t','2','-c:v','libx264','-g','4','-c:a','aac','-f','hls','-hls_time','1',
            '-hls_list_size','0','-hls_segment_type','fmp4','-hls_fmp4_init_filename','second-init.mp4',
            str(media/'second.m3u8')],check=True,capture_output=True,timeout=20)
        right=parse_media_playlist((media/'second.m3u8').read_bytes(),'http://127.0.0.1/second.m3u8')
        for path in media.iterdir():self.server.payloads[path.name]=path.read_bytes()
        self.plan=replace(self.plan,segments=(*self.plan.segments[:2],
            *(replace(segment,sequence=i+2,discontinuity=discontinuity) for i,segment in enumerate(right.segments))))
        job=self.activate();self.start(job);final=self.assert_complete(job)
        self.assertFalse(list(Path(job['destination']).glob('.gdd-*')))
        raw=subprocess.check_output([str(self.backend.ffmpeg),'-v','error','-i',str(final),
            '-map','0:v:0','-f','framemd5','-']).decode()
        hashes=[line.rsplit(',',1)[-1].strip() for line in raw.splitlines() if line and not line.startswith('#')]
        self.assertEqual(len(set(hashes[:8])),1);self.assertEqual(len(set(hashes[8:])),1)
        self.assertNotEqual(hashes[0],hashes[-1])
        self.assertEqual(sum(ident=='second-init.mp4' for ident,_ in self.server.requests_seen),1)
        # Decode the two independently encoded tones away from the boundary.
        # This catches reversed/missing audio while allowing AAC priming/padding.
        from array import array
        pcm=array('h',subprocess.check_output([str(self.backend.ffmpeg),'-v','error','-xerror',
            '-i',str(final),'-map','0:a:0','-f','s16le','-ar','8000','-ac','1','-']))
        for start,wanted in ((.75,400),(3,800)):
            samples=pcm[int(start*8000):int((start+.5)*8000)]
            self.assertEqual(len(samples),4000)
            self.assertGreater(max(abs(value) for value in samples),100)
            crossings=sum(a<=0<b for a,b in zip(samples,samples[1:]))
            self.assertAlmostEqual(crossings*2,wanted,delta=20)

    def test_five_timelines_use_balanced_composition_and_preserve_all_frames(self):
        from dataclasses import replace
        self.prepare()
        segments=(*self.plan.segments,self.plan.segments[0])
        self.plan=replace(self.plan,segments=tuple(replace(segment,sequence=i,discontinuity=i)
                          for i,segment in enumerate(segments)))
        job=self.activate();self.start(job);self.assert_complete(job,frames=20)
        self.assertFalse(list(Path(job['destination']).glob('.gdd-*')))

    def test_discontinuous_post_publish_failure_recovers_without_network(self):
        from dataclasses import replace
        import drive_downloader.storage as storage_module
        self.prepare()
        self.plan=replace(self.plan,segments=tuple(replace(segment,discontinuity=int(i>=2))
                          for i,segment in enumerate(self.plan.segments)))
        job=self.activate();original=storage_module.publish_noreplace
        def interrupted(parent,part,final):
            result=original(parent,part,final)
            if final=='HLS sample.mkv':raise RuntimeError('fixture post-publication failure')
            return result
        with patch.object(storage_module,'publish_noreplace',side_effect=interrupted):
            self.start(job);wait_for(lambda:self.engine.get(job['id'])['state']=='failed')
        count=len(self.server.requests_seen)
        self.engine.close();self.engine=self.open_engine()
        self.resolve.side_effect=AssertionError('unexpected resolution')
        with patch('drive_downloader.media_hls_compose.concat_timelines',side_effect=AssertionError('unexpected assembly')):
            self.engine.start();self.engine.action(job['id'],'retry');self.assert_complete(job)
        self.assertEqual(len(self.server.requests_seen),count)
        self.assertFalse(list(Path(job['destination']).glob('.gdd-*')))

    def test_pause_during_timeline_union_then_resume_keeps_completed_resources(self):
        from dataclasses import replace
        from drive_downloader.media_process import WorkerError
        import time
        self.prepare()
        self.plan=replace(self.plan,segments=tuple(replace(segment,discontinuity=int(i>=2))
                          for i,segment in enumerate(self.plan.segments)))
        job=self.activate();started=threading.Event()
        def wait_for_pause(*args,**kwargs):
            started.set()
            while not kwargs['cancel_event'].is_set():time.sleep(.01)
            raise WorkerError('cancelled')
        with patch('drive_downloader.media_hls_compose.concat_timelines',side_effect=wait_for_pause):
            self.start(job);self.assertTrue(started.wait(5))
            self.engine.action(job['id'],'pause');wait_for(lambda:not self.engine.active)
        rows=self.engine.db.rows('SELECT * FROM media_segments')
        self.assertTrue(all(row['state']=='completed' for row in rows))
        self.assertFalse(list(Path(job['destination']).glob('.gdd-hls-output-*')))
        self.assertFalse((Path(job['destination'])/'HLS sample.mkv').exists())
        identities={row['path']:(Path(job['destination'])/row['path']).stat().st_ino for row in rows}
        with patch.object(self.engine,'_cleanup_hls_resources'):
            self.engine.action(job['id'],'resume');self.assert_complete(job)
        self.assertEqual(identities,{path:(Path(job['destination'])/path).stat().st_ino for path in identities})

    def test_timeline_space_limit_preserves_resources_and_unknown_files(self):
        from dataclasses import replace
        from drive_downloader.media_hls_compose import compose_hls
        self.prepare()
        self.plan=replace(self.plan,segments=tuple(replace(segment,discontinuity=int(i>=2))
                          for i,segment in enumerate(self.plan.segments)))
        job=self.activate();unknown=Path(job['destination'])/'.gdd-hls-output-unknown.part'
        unknown.write_bytes(b'user-owned')
        def limited(*args,**kwargs):
            kwargs['max_workspace_bytes']=1024
            return compose_hls(*args,**kwargs)
        with patch('drive_downloader.media_hls_jobs.compose_hls',side_effect=limited):
            self.start(job);wait_for(lambda:self.engine.get(job['id'])['state']=='failed')
            wait_for(lambda:not self.engine.active)
        self.assertEqual(unknown.read_bytes(),b'user-owned')
        self.assertFalse((Path(job['destination'])/'HLS sample.mkv').exists())
        self.assertTrue(all(row['state']=='completed' for row in self.engine.db.rows('SELECT * FROM media_segments')))
        self.assertEqual(list(Path(job['destination']).glob('.gdd-hls-output-*')),[unknown])

    def interrupted(self):
        self.prepare();self.server.modes['index1.ts']='503'
        job=self.activate();self.start(job)
        def pending_retry():
            return self.engine.db.rows("SELECT id,next_attempt FROM files WHERE job_id=? "
                                       "AND state='pending' AND next_attempt>0", (job['id'],))

        retry=wait_for(pending_retry)
        self.engine.close();self.server.modes['index1.ts']='normal';self.engine=self.open_engine()
        self.assertEqual(pending_retry(),retry)
        # Let the durable retry deadline elapse before exercising recovery.
        self.engine.db.execute('UPDATE files SET next_attempt=0 WHERE id=?',(retry[0]['id'],))
        self.engine.db.execute('UPDATE recovery SET value=0 WHERE key=?',(self.engine._provider_key(job),))
        return job

    def test_restart_revalidates_and_reuses_completed_segments(self):
        job=self.interrupted();self.engine.start();self.assert_complete(job)
        self.assertEqual(sum(ident=='index0.ts' for ident,_ in self.server.requests_seen),2)
        self.assertEqual(sum(ident=='index1.ts' for ident,_ in self.server.requests_seen),2)

    def test_changed_local_segment_is_preserved_and_rejected(self):
        job=self.interrupted()
        row=self.engine.db.rows("SELECT * FROM media_segments WHERE state='completed'")[0]
        path=Path(job['destination'])/row['path'];path.write_bytes(b'user-modified')
        self.engine.start();wait_for(lambda:self.engine.get(job['id'])['state']=='failed')
        self.assertEqual(path.read_bytes(),b'user-modified')
        self.assertFalse((Path(job['destination'])/'HLS sample.mkv').exists())

    def test_missing_processor_rejects_activation(self):
        self.prepare();self.engine.media.merge_backend=None
        with self.assertRaises(AppError):self.activate()
        self.assertFalse(self.engine.jobs())
        self.assertEqual(self.engine.db.rows('PRAGMA user_version')[0]['user_version'],4)

    def test_post_publish_failure_recovers_receipt_without_network_or_remux(self):
        import drive_downloader.storage as storage_module
        self.prepare();job=self.activate();original=storage_module.publish_noreplace
        def interrupted(parent,part,final):
            result=original(parent,part,final)
            if final=='HLS sample.mkv':raise RuntimeError('fixture post-publication failure')
            return result
        with patch.object(storage_module,'publish_noreplace',side_effect=interrupted):
            self.start(job);wait_for(lambda:self.engine.get(job['id'])['state']=='failed')
        count=len(self.server.requests_seen)
        self.engine.close();self.engine=self.open_engine()
        with patch('drive_downloader.media_hls_jobs.remux_track',side_effect=AssertionError('unexpected remux')):
            self.resolve.side_effect=AssertionError('unexpected resolution')
            self.engine.start();self.engine.action(job['id'],'retry');self.assert_complete(job)
        self.assertEqual(len(self.server.requests_seen),count)
        self.assertFalse(list(Path(job['destination']).glob('.gdd-*')))

    def test_invalid_discontinuity_order_is_rejected_before_segment_transfer(self):
        from dataclasses import replace
        self.prepare();segments=list(self.plan.segments);segments[1]=replace(segments[1],discontinuity=1)
        self.plan=replace(self.plan,segments=tuple(segments));job=self.activate();self.start(job)
        wait_for(lambda:self.engine.get(job['id'])['state']=='failed')
        self.assertFalse(self.server.requests_seen)


    def test_pause_during_manifest_resolution_then_resume(self):
        import time
        from drive_downloader.media_process import WorkerError
        self.prepare();job=self.activate();started=threading.Event()
        def slow():
            started.set()
            while self.engine.get(job['id'])['state']=='running':time.sleep(.01)
            raise WorkerError('cancelled')
        self.resolve.side_effect=slow
        self.start(job);self.assertTrue(started.wait(3))
        self.engine.action(job['id'],'pause');wait_for(lambda:not self.engine.active)
        self.assertEqual(self.engine.db.rows('SELECT state FROM files')[0]['state'],'pending')
        self.resolve.side_effect=lambda:self.plan
        self.engine.action(job['id'],'resume');self.assert_complete(job)

    def test_transient_manifest_failure_stays_retryable(self):
        from drive_downloader.media_hls import HLSPlanError
        self.prepare();job=self.activate();self.resolve.side_effect=[HLSPlanError('hls_manifest_retry'),self.plan]
        self.start(job)
        wait_for(lambda:self.engine.db.rows("SELECT id FROM files WHERE state='pending' AND next_attempt>0"))
        self.assertFalse(self.server.requests_seen)
        self.engine.db.execute('UPDATE files SET next_attempt=0')
        self.engine.db.execute('UPDATE recovery SET value=0')
        self.assert_complete(job)

    def test_changed_manifest_preserves_resources_and_stops_before_more_transfers(self):
        from dataclasses import replace
        job=self.interrupted();count=len(self.server.requests_seen)
        first=self.plan.segments[0]
        changed=replace(first,duration=first.duration-1)
        self.plan=replace(self.plan,segments=(changed,*self.plan.segments[1:]))
        self.engine.start();wait_for(lambda:self.engine.get(job['id'])['state']=='failed')
        self.assertEqual(len(self.server.requests_seen),count)
        self.assertTrue(self.engine.db.rows("SELECT id FROM media_segments WHERE state='completed'"))


    def test_manifest_retry_after_is_persisted_across_reopen(self):
        import time
        from drive_downloader.media_hls import HLSRetryError
        self.prepare();job=self.activate();self.resolve.side_effect=HLSRetryError(120)
        before=time.time();self.start(job)
        wait_for(lambda:self.engine.db.rows("SELECT id FROM files WHERE state='pending' AND next_attempt>0"))
        wait_for(lambda:not self.engine.active)
        row=self.engine.db.rows('SELECT next_attempt FROM files')[0]
        self.assertGreaterEqual(row['next_attempt'],before+120)
        recovery=self.engine.db.rows("SELECT value FROM recovery WHERE key LIKE 'provider_retry_at:%'")
        self.assertTrue(recovery);self.assertGreaterEqual(recovery[0]['value'],before+120)
        self.assertFalse(self.server.requests_seen)
        self.engine.close();self.engine=self.open_engine()
        self.assertEqual(self.engine.db.rows('SELECT next_attempt FROM files')[0],row)
        self.resolve.side_effect=lambda:self.plan
        self.engine.db.execute('UPDATE files SET next_attempt=0');self.engine.db.execute('UPDATE recovery SET value=0')
        self.engine.start();self.assert_complete(job)


    def test_refreshed_signed_urls_resume_after_remote_bytes_match(self):
        from dataclasses import replace
        job=self.interrupted()
        self.plan=replace(self.plan,segments=tuple(replace(s,resource=replace(s.resource,url=s.resource.url+'?ROTATED')) for s in self.plan.segments))
        self.engine.start();self.assert_complete(job)
        self.assertEqual(sum(ident=='index0.ts' for ident,_ in self.server.requests_seen),2)
        with self.engine.db.mutex:self.assertNotIn('ROTATED','\n'.join(self.engine.db.conn.iterdump()))

    def test_changed_remote_bytes_with_same_url_are_not_mixed(self):
        job=self.interrupted()
        row=self.engine.db.rows("SELECT * FROM media_segments WHERE state='completed'")[0]
        local=Path(job['destination'])/row['path'];expected=local.read_bytes()
        self.server.payloads['index0.ts']=b'X'+self.server.payloads['index0.ts'][1:]
        self.engine.start();wait_for(lambda:self.engine.get(job['id'])['state']=='failed')
        self.assertEqual(local.read_bytes(),expected)
        self.assertFalse((Path(job['destination'])/'HLS sample.mkv').exists())


    def test_refreshed_url_verifies_partial_prefix_then_resumes_with_new_etag(self):
        from dataclasses import replace
        job=self.interrupted()
        row=self.engine.db.rows('SELECT * FROM media_segments WHERE ordinal=1')[0]
        prefix=self.server.payloads['index1.ts'][:100];self.assertEqual(len(prefix),100)
        directory=(Path(job['destination'])/row['path']).parent
        (directory/f'.gdd-{row["id"]}.part').write_bytes(prefix)
        self.engine.db.execute('UPDATE media_segments SET bytes=?,prefix_hash=?,etag=? WHERE id=?',
            (100,hashlib.sha256(prefix).hexdigest(),'"old"',row['id']))
        self.plan=replace(self.plan,segments=tuple(replace(s,resource=replace(s.resource,url=s.resource.url+'?NEW')) for s in self.plan.segments))
        self.engine.start();self.assert_complete(job)
        requests=[headers for ident,headers in self.server.requests_seen if ident=='index1.ts']
        self.assertEqual(len(requests),3)  # failed request, prefix verification, resumed transfer
        self.assertNotIn('Range',requests[1])
        self.assertEqual(requests[2]['Range'],'bytes=100-')
        self.assertEqual(requests[2]['If-Range'],'"v1"')

    def test_expired_segment_re_resolves_after_persisted_wait_and_restart(self):
        import time
        from dataclasses import replace
        self.prepare();self.server.modes['index1.ts']='403'
        job=self.activate();self.start(job)
        wait_for(lambda:self.engine.db.rows("SELECT id FROM files WHERE state='pending' AND next_attempt>0"))
        wait_for(lambda:not self.engine.active)
        row=self.engine.db.rows('SELECT * FROM files')[0]
        self.assertGreater(row['next_attempt'],time.time()+20)
        self.assertEqual(self.engine.db.rows('SELECT failures FROM media_hls_refresh')[0]['failures'],1)
        self.engine.close();self.engine=self.open_engine()
        self.assertEqual(self.engine.db.rows('SELECT failures FROM media_hls_refresh')[0]['failures'],1)
        self.server.modes['index1.ts']='normal'
        self.plan=replace(self.plan,segments=tuple(replace(s,resource=replace(s.resource,url=s.resource.url+'?FRESH')) for s in self.plan.segments))
        # Advance only the isolated fixture clock deadlines; production waits remain.
        self.engine.db.execute('UPDATE files SET next_attempt=0')
        self.engine.db.execute('UPDATE recovery SET value=0')
        self.engine.start();self.assert_complete(job)
        self.assertEqual(self.engine.db.rows('SELECT * FROM media_hls_refresh'),[])
        self.assertGreaterEqual(self.resolve.call_count,2)

    def test_persistent_refusal_stops_after_two_refreshes(self):
        self.prepare();self.server.modes['index0.ts']='403'
        job=self.activate();self.start(job)
        for failures in (1,2):
            wait_for(lambda:self.engine.db.rows("SELECT id FROM files WHERE state='pending' AND next_attempt>0"))
            wait_for(lambda:not self.engine.active)
            self.assertEqual(self.engine.db.rows('SELECT failures FROM media_hls_refresh')[0]['failures'],failures)
            self.engine.close();self.engine=self.open_engine()
            self.engine.db.execute('UPDATE files SET next_attempt=0')
            self.engine.db.execute('UPDATE recovery SET value=0')
            self.engine.start()
        wait_for(lambda:self.engine.get(job['id'])['state']=='failed')
        self.assertEqual(self.resolve.call_count,3)
        self.assertEqual(sum(ident=='index0.ts' for ident,_ in self.server.requests_seen),3)
        self.assertFalse((Path(job['destination'])/'HLS sample.mkv').exists())

    def test_manifest_refusal_uses_same_durable_budget_as_resources(self):
        import time
        from drive_downloader.media_hls import HLSReferenceExpired
        self.prepare();self.resolve.side_effect=HLSReferenceExpired(120)
        job=self.activate();self.start(job)
        wait_for(lambda:self.engine.db.rows("SELECT id FROM files WHERE state='pending' AND next_attempt>0"))
        wait_for(lambda:not self.engine.active)
        self.assertGreater(self.engine.db.rows('SELECT next_attempt FROM files')[0]['next_attempt'],time.time()+110)
        self.assertFalse(self.server.requests_seen)
        self.engine.close();self.engine=self.open_engine()
        self.assertEqual(self.engine.db.rows('SELECT failures FROM media_hls_refresh')[0]['failures'],1)
        self.resolve.side_effect=lambda:self.plan
        self.server.modes['index0.ts']='403'
        self.engine.db.execute('UPDATE files SET next_attempt=0');self.engine.db.execute('UPDATE recovery SET value=0')
        self.engine.start()
        wait_for(lambda:self.engine.db.rows("SELECT id FROM files WHERE state='pending' AND next_attempt>0"))
        wait_for(lambda:not self.engine.active)
        self.assertEqual(self.engine.db.rows('SELECT failures FROM media_hls_refresh')[0]['failures'],2)
        self.engine.close();self.engine=self.open_engine()
        self.resolve.side_effect=HLSReferenceExpired(120)
        self.engine.db.execute('UPDATE files SET next_attempt=0');self.engine.db.execute('UPDATE recovery SET value=0')
        self.engine.start();wait_for(lambda:self.engine.get(job['id'])['state']=='failed')
        self.assertEqual(self.resolve.call_count,3)
        self.assertEqual(len(self.server.requests_seen),1)

    def test_manifest_refusal_can_recover_after_fresh_resolution(self):
        from drive_downloader.media_hls import HLSReferenceExpired
        self.prepare();self.resolve.side_effect=HLSReferenceExpired(0)
        job=self.activate();self.start(job)
        wait_for(lambda:self.engine.db.rows("SELECT id FROM files WHERE state='pending' AND next_attempt>0"))
        wait_for(lambda:not self.engine.active)
        self.engine.close();self.engine=self.open_engine()
        self.resolve.side_effect=lambda:self.plan
        self.engine.db.execute('UPDATE files SET next_attempt=0');self.engine.db.execute('UPDATE recovery SET value=0')
        self.engine.start();self.assert_complete(job)
        self.assertEqual(self.engine.db.rows('SELECT * FROM media_hls_refresh'),[])

    def test_extractor_refusal_shares_budget_and_temporary_status_keeps_wait(self):
        import time
        from drive_downloader.media_discovery import MediaDiscoveryHTTPError
        self.prepare();self.resolve.side_effect=MediaDiscoveryHTTPError(503,120)
        job=self.activate();self.start(job)
        wait_for(lambda:self.engine.db.rows("SELECT id FROM files WHERE state='pending' AND next_attempt>0"))
        wait_for(lambda:not self.engine.active)
        self.assertGreater(self.engine.db.rows('SELECT next_attempt FROM files')[0]['next_attempt'],time.time()+110)
        self.engine.close();self.engine=self.open_engine()
        from drive_downloader.media_segment_store import SegmentInventory
        inventory=SegmentInventory(self.engine.db)
        self.assertTrue(inventory.claim_reference_refresh(self.engine.db.rows('SELECT id FROM files')[0]['id']))
        self.assertTrue(inventory.claim_reference_refresh(self.engine.db.rows('SELECT id FROM files')[0]['id']))
        self.resolve.side_effect=MediaDiscoveryHTTPError(403,120)
        self.engine.db.execute('UPDATE files SET next_attempt=0');self.engine.db.execute('UPDATE recovery SET value=0')
        self.engine.start();wait_for(lambda:self.engine.get(job['id'])['state']=='failed')
        self.assertFalse(self.server.requests_seen)

    def test_recovered_cleanup_retains_replaced_linked_and_unknown_resources(self):
        import drive_downloader.storage as storage_module
        self.prepare();job=self.activate();original=storage_module.publish_noreplace
        def interrupted(parent,part,final):
            result=original(parent,part,final)
            if final=='HLS sample.mkv':raise RuntimeError('fixture post-publication failure')
            return result
        with patch.object(storage_module,'publish_noreplace',side_effect=interrupted):
            self.start(job);wait_for(lambda:self.engine.get(job['id'])['state']=='failed')
        self.engine.close();self.engine=self.open_engine()
        rows=self.engine.db.rows('SELECT * FROM media_segments ORDER BY ordinal')
        self.assertGreaterEqual(len(rows),4)
        paths=[Path(job['destination'])/row['path'] for row in rows]
        content=paths[0].read_bytes();replacement=paths[0].with_name('replacement')
        replacement.write_bytes(content);replacement.replace(paths[0])
        extra=paths[1].with_name('user-link');os.link(paths[1],extra)
        paths[2].write_bytes(b'user-modified')
        unknown=paths[0].with_name('unknown');unknown.write_bytes(b'user-file')
        with patch('drive_downloader.media_hls_jobs.remux_track',side_effect=AssertionError('unexpected remux')):
            self.resolve.side_effect=AssertionError('unexpected resolution')
            self.engine.start();self.engine.action(job['id'],'retry');self.assert_complete(job)
        self.assertEqual(paths[0].read_bytes(),content)
        self.assertTrue(paths[1].exists());self.assertTrue(extra.exists())
        self.assertEqual(paths[2].read_bytes(),b'user-modified')
        self.assertEqual(unknown.read_bytes(),b'user-file')
        self.assertFalse(paths[3].exists())

    def test_old_receiptless_resources_are_retained_after_final_recovery(self):
        import drive_downloader.storage as storage_module
        self.prepare();job=self.activate();original=storage_module.publish_noreplace
        def interrupted(parent,part,final):
            result=original(parent,part,final)
            if final=='HLS sample.mkv':raise RuntimeError('fixture post-publication failure')
            return result
        with patch.object(storage_module,'publish_noreplace',side_effect=interrupted):
            self.start(job);wait_for(lambda:self.engine.get(job['id'])['state']=='failed')
        self.engine.close();self.engine=self.open_engine()
        paths=[Path(job['destination'])/r['path'] for r in self.engine.db.rows('SELECT path FROM media_segments')]
        self.engine.db.execute('DROP TABLE media_segment_receipts')
        self.resolve.side_effect=AssertionError('unexpected resolution')
        self.engine.start();self.engine.action(job['id'],'retry');self.assert_complete(job)
        self.assertTrue(all(p.exists() for p in paths))

    def completed_with_resources(self):
        self.prepare();job=self.activate()
        with patch.object(self.engine,'_cleanup_hls_resources'):
            self.start(job);final=self.assert_complete(job)
        resources=[Path(job['destination'])/r['path'] for r in self.engine.db.rows('SELECT path FROM media_segments')]
        self.assertTrue(all(p.exists() for p in resources))
        self.engine.close();self.engine=self.open_engine()
        return job,final,resources

    def test_startup_reconciles_completed_job_without_network(self):
        job,final,resources=self.completed_with_resources()
        expected=final.read_bytes();count=len(self.server.requests_seen)
        self.resolve.side_effect=AssertionError('unexpected resolution')
        with patch('drive_downloader.media_hls_jobs.remux_track',side_effect=AssertionError('unexpected remux')):
            self.engine.start();self.engine.cleanup_future.result(timeout=10)
        self.assertFalse(any(p.exists() for p in resources))
        self.assertEqual(final.read_bytes(),expected)
        self.assertEqual(len(self.server.requests_seen),count)
        self.assertEqual(self.engine.get(job['id'])['state'],'completed')

    def test_startup_retains_resources_if_final_changed_or_symlinked(self):
        job,final,resources=self.completed_with_resources()
        final.write_bytes(b'user-modified')
        self.engine.start();self.engine.cleanup_future.result(timeout=10)
        self.assertTrue(all(p.exists() for p in resources))
        other=final.with_name('user-file');other.write_bytes(b'user-data')
        final.unlink();final.symlink_to(other)
        self.engine._reconcile_completed_media()
        self.assertTrue(all(p.exists() for p in resources))
        self.assertEqual(other.read_bytes(),b'user-data')

    def test_startup_preserves_changed_resource_while_cleaning_intact_resources(self):
        job,final,resources=self.completed_with_resources()
        resources[0].write_bytes(b'user-modified')
        self.engine.start();self.engine.cleanup_future.result(timeout=10)
        self.assertEqual(resources[0].read_bytes(),b'user-modified')
        self.assertFalse(any(p.exists() for p in resources[1:]))

    def test_startup_reconciles_completed_file_before_job_state_settles(self):
        job,final,resources=self.completed_with_resources()
        self.engine.db.execute("UPDATE jobs SET state='running' WHERE id=?",(job['id'],))
        self.resolve.side_effect=AssertionError('unexpected resolution')
        self.engine._reconcile_completed_media()
        self.assertEqual(self.engine.get(job['id'])['state'],'running')
        self.assertFalse(any(p.exists() for p in resources))
        self.engine.start()
        wait_for(lambda:self.engine.get(job['id'])['state']=='completed')

    def test_staging_receipts_clean_intact_but_retain_changed_and_unknown(self):
        job,final,resources=self.completed_with_resources()
        file_id=self.engine.db.rows('SELECT id FROM files')[0]['id']
        directory=Path(job['destination'])/f'.gdd-hls-{file_id}'
        intact=directory/'assembly-intact.part';changed=directory/'assembly-changed.part'
        unknown=directory/'assembly-unknown.part'
        for path in (intact,changed):
            fd=os.open(path,os.O_CREAT|os.O_EXCL|os.O_RDWR,0o600)
            try:
                os.write(fd,b'owned-staging');os.fsync(fd)
                self.engine._record_media_staging(file_id,str(path.relative_to(job['destination'])),fd,
                    {'bytes':13,'sha256':hashlib.sha256(b'owned-staging').hexdigest()})
            finally:os.close(fd)
        changed.write_bytes(b'user-modified');unknown.write_bytes(b'unknown-owner')
        self.engine.start();self.engine.cleanup_future.result(timeout=10)
        self.assertFalse(intact.exists())
        self.assertEqual(changed.read_bytes(),b'user-modified')
        self.assertEqual(unknown.read_bytes(),b'unknown-owner')
        self.assertFalse(any(p.exists() for p in resources))

    def test_staging_only_residual_triggers_verified_cleanup(self):
        job,final,resources=self.completed_with_resources()
        file_id=self.engine.db.rows('SELECT id FROM files')[0]['id']
        for resource in resources:resource.unlink()
        path=Path(job['destination'])/f'.gdd-hls-output-{file_id}-owned.part'
        fd=os.open(path,os.O_CREAT|os.O_EXCL|os.O_RDWR,0o600)
        try:
            os.write(fd,b'owned');os.fsync(fd)
            self.engine._record_media_staging(file_id,path.name,fd,
                {'bytes':5,'sha256':hashlib.sha256(b'owned').hexdigest()})
        finally:os.close(fd)
        self.engine.start();self.engine.cleanup_future.result(timeout=10)
        self.assertFalse(path.exists())
        self.assertTrue(final.exists())
