"""Real owned HTTP/codec tests; extractor and manifest resolution are fixtures."""
import hashlib
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
import sys
import unittest
from unittest.mock import patch
from urllib.parse import parse_qs,urlsplit

from tests.legacy_storage import legacy_storage_source
from drive_downloader.http_transport import PinnedHTTPClient
from drive_downloader.media_catalog import MediaItem,MediaSelection
from drive_downloader.media_hls import parse_media_playlist
from drive_downloader.media_reference import HLSMediaReference
from drive_downloader.media_merge import probe_tracks
from tests import test_media_pair_jobs as pair_fixture
from tests.test_engine import wait_for


@unittest.skipUnless(shutil.which('ffmpeg') and shutil.which('ffprobe'),'Local FFmpeg dependency absent')
class SegmentedPairTests(unittest.TestCase):
    open_engine=pair_fixture.MediaPairJobTests.open_engine
    resolve=pair_fixture.MediaPairJobTests.resolve
    tearDown=pair_fixture.MediaPairJobTests.tearDown
    activate=pair_fixture.MediaPairJobTests.activate
    start=pair_fixture.MediaPairJobTests.start

    def setUp(self):
        pair_fixture.MediaPairJobTests.setUp(self)
        pinned=PinnedHTTPClient(allow_private=True,allowed_ports=(self.server.server_port,))
        class FixtureClient:
            def open(inner,url,headers=None):
                parsed=urlsplit(url)
                self.assertEqual(parsed.netloc,'127.0.0.1')
                ident=parse_qs(parsed.query).get('id',[parsed.path.lstrip('/')])[0]
                return pinned.open(f'http://127.0.0.1:{self.server.server_port}/file?id={ident}',headers=headers)
        self.client=FixtureClient()
        self.engine.close();self.engine=self.open_engine()
        self.plans={}
        for kind in ('video','audio'):
            manifest=self.root/(kind+'.m3u8')
            source=(['-f','lavfi','-i','color=c=red:s=32x24:r=4','-c:v','libx264','-g','4']
                    if kind=='video' else ['-f','lavfi','-i','sine=frequency=400:sample_rate=8000','-c:a','aac'])
            subprocess.run([str(self.backend.ffmpeg),'-v','error',*source,'-t','2','-f','hls',
                '-hls_time','1','-hls_list_size','0',str(manifest)],check=True,capture_output=True,timeout=15)
            self.plans[kind]=parse_media_playlist(manifest.read_bytes(),f'http://127.0.0.1/{kind}.m3u8')
            for path in self.root.glob(kind+'*.ts'):self.server.payloads[path.name]=path.read_bytes()
        def resolve_hls(page,selection,**kwargs):
            self.assertEqual(selection,self.selection)
            ident=kwargs['format_id']
            return HLSMediaReference(self.catalog,selection,f'http://127.0.0.1/{ident}.m3u8',ident)
        patch('drive_downloader.media_provider.resolve_hls',side_effect=resolve_hls).start()
        patch.object(HLSMediaReference,'load_plan',autospec=True,
                     side_effect=lambda reference,**kwargs:self.plans[reference.format_id]).start()

    def prepare(self,video=True,audio=True):
        self.source_paths={'video':self.root/('video.m3u8' if video else 'video.mkv'),
                           'audio':self.root/('audio.m3u8' if audio else 'audio.wav')}
        self.catalog=MediaItem.from_extractor({'extractor_key':'Generic','id':'pair','title':'Pair','formats':[
            {'format_id':'video','ext':'mp4' if video else 'mkv','protocol':'m3u8_native' if video else 'https',
             'vcodec':'h264' if video else 'ffv1','acodec':'none'},
            {'format_id':'audio','ext':'m4a' if audio else 'wav','protocol':'m3u8_native' if audio else 'https',
             'vcodec':'none','acodec':'aac' if audio else 'pcm_s16le'}]})
        self.selection=MediaSelection('Generic','pair','combined',('audio','video'))
        draft=self.engine.media_drafts.create('https://page.example/segmented-pair',self.catalog)
        self.draft=self.engine.media_drafts.select(draft['id'],self.selection,expected_revision=1)
        return self.activate()

    def complete(self,job,codecs):
        wait_for(lambda:self.engine.get(job['id'])['state'] in ('completed','failed'))
        self.assertEqual(self.engine.get(job['id'])['state'],'completed',self.engine.files(job['id']))
        wait_for(lambda:not self.engine.active)
        final=Path(job['destination'])/'Pair.mkv'
        fd=os.open(final,os.O_RDONLY)
        try:self.assertEqual(probe_tracks(self.backend,fd),codecs)
        finally:os.close(fd)
        subprocess.run([str(self.backend.ffmpeg),'-v','error','-xerror','-i',str(final),'-f','null','-'],
                       check=True,capture_output=True,timeout=15)
        def decoded(path,kind):
            options=['-f','framemd5'] if kind=='video' else ['-c:a','pcm_s16le','-f','s16le']
            data=subprocess.check_output([str(self.backend.ffmpeg),'-v','error','-i',str(path),
                '-map','0:v:0' if kind=='video' else '0:a:0',*options,'-'],timeout=15)
            if kind=='video':
                return [line.rsplit(b',',1)[-1].strip() for line in data.splitlines() if line and not line.startswith(b'#')]
            return data
        for kind in ('video','audio'):
            self.assertEqual(decoded(final,kind),decoded(self.source_paths[kind],kind))
        row=self.engine.db.rows('SELECT * FROM files WHERE job_id=?',(job['id'],))[0]
        self.assertEqual(row['local_hash'],hashlib.sha256(final.read_bytes()).hexdigest())
        self.assertEqual(row['verification'],'local-assembly')
        self.assertFalse(list(Path(job['destination']).glob('.gdd-*')))
        return final

    def test_hls_video_and_hls_audio(self):
        job=self.prepare();self.start(job)
        self.complete(job,[('video','h264'),('audio','aac')])
        self.assertEqual({r['track_key'] for r in self.engine.db.rows('SELECT track_key FROM media_segment_plans')},{'video','audio'})

    def test_hls_video_and_direct_audio(self):
        job=self.prepare(audio=False);self.start(job)
        self.complete(job,[('video','h264'),('audio','pcm_s16le')])

    def test_direct_video_and_hls_audio(self):
        job=self.prepare(video=False);self.start(job)
        self.complete(job,[('video','ffv1'),('audio','aac')])

    def test_restart_after_second_hls_track_failure_preserves_first_resources(self):
        self.server.modes['audio0.ts']='503'
        job=self.prepare();self.start(job)
        wait_for(lambda:self.engine.db.rows("SELECT id FROM files WHERE state='pending' AND next_attempt>0"))
        self.engine.close()
        self.engine=self.open_engine()
        rows=self.engine.db.rows("SELECT * FROM media_segments WHERE track_key='video'")
        self.assertTrue(rows);self.assertTrue(all(row['state']=='completed' for row in rows))
        paths=[Path(job['destination'])/row['path'] for row in rows]
        identities=[(path.stat().st_ino,hashlib.sha256(path.read_bytes()).hexdigest()) for path in paths]
        self.server.modes['audio0.ts']='normal'
        self.engine.db.execute('UPDATE files SET next_attempt=0')
        self.engine.db.execute('UPDATE recovery SET value=0 WHERE key=?',(self.engine._provider_key(job),))
        original=self.engine._download_hls_track
        def verify_preserved(*args,**kwargs):
            result=original(*args,**kwargs)
            if args[4]=='video':
                self.assertEqual(identities,[(p.stat().st_ino,hashlib.sha256(p.read_bytes()).hexdigest()) for p in paths])
            return result
        with patch.object(self.engine,'_download_hls_track',side_effect=verify_preserved):
            self.engine.start()
            self.complete(job,[('video','h264'),('audio','aac')])

    def test_schema8_backup_and_previous_engine_rejection(self):
        self.prepare()
        self.assertEqual(self.engine.db.rows('PRAGMA user_version'),[{'user_version':8}])
        backup=next(self.root.glob('jobs.db.pre-media-v4-*.bak'))
        with sqlite3.connect(backup) as db:self.assertEqual(db.execute('PRAGMA user_version').fetchone()[0],4)
        source=legacy_storage_source('b6c39e2')
        path=self.root/'previous.py';path.write_text(source)
        self.engine.close()
        code="ns={'__package__':'drive_downloader'};exec(compile(open(%r).read(),'previous','exec'),ns);ns['Database'](%r)"%(str(path),str(self.root/'jobs.db'))
        try:result=subprocess.run([sys.executable,'-c',code],capture_output=True,text=True)
        finally:self.engine=self.open_engine()
        self.assertNotEqual(result.returncode,0)
        self.assertIn('Base de datos de una versión posterior',result.stderr)

    def test_pause_during_second_hls_resolution_preserves_pending(self):
        import threading,time
        from drive_downloader.media_discovery import MediaDiscoveryError
        started=threading.Event()
        def resolve(page,selection,**options):
            ident=options['format_id']
            if ident=='audio':
                started.set()
                while not options['cancel_event'].is_set():time.sleep(.01)
                raise MediaDiscoveryError('media_worker_cancelled')
            return HLSMediaReference(self.catalog,selection,f'http://127.0.0.1/{ident}.m3u8',ident)
        job=self.prepare()
        with patch('drive_downloader.media_provider.resolve_hls',side_effect=resolve):
            self.start(job);self.assertTrue(started.wait(5))
            self.engine.action(job['id'],'pause')
            wait_for(lambda:not self.engine.active)
            self.assertEqual(self.engine.get(job['id'])['state'],'paused')
            self.assertEqual(self.engine.db.rows('SELECT state FROM files')[0]['state'],'pending')
            self.assertFalse((Path(job['destination'])/'Pair.mkv').exists())
        self.engine.action(job['id'],'resume')
        self.complete(job,[('video','h264'),('audio','aac')])

    def test_final_publication_failure_recovers_without_network_or_merge(self):
        import drive_downloader.storage as storage_module
        publish=storage_module.publish_noreplace
        def interrupted(parent,part,final):
            result=publish(parent,part,final)
            if final=='Pair.mkv':raise RuntimeError('fixture after publication')
            return result
        job=self.prepare()
        with patch.object(storage_module,'publish_noreplace',side_effect=interrupted):
            self.start(job)
            wait_for(lambda:self.engine.get(job['id'])['state']=='failed')
            wait_for(lambda:not self.engine.active)
        final=Path(job['destination'])/'Pair.mkv'
        identity=(final.stat().st_ino,hashlib.sha256(final.read_bytes()).hexdigest())
        count=len(self.server.requests_seen)
        self.engine.close();self.engine=self.open_engine()
        with patch('drive_downloader.media_provider.resolve_hls',side_effect=AssertionError('unexpected resolver')), \
             patch('drive_downloader.media_merge.merge_tracks',side_effect=AssertionError('unexpected merge')):
            self.engine.start();self.engine.action(job['id'],'retry')
            self.complete(job,[('video','h264'),('audio','aac')])
        self.assertEqual(identity,(final.stat().st_ino,hashlib.sha256(final.read_bytes()).hexdigest()))
        self.assertEqual(count,len(self.server.requests_seen))

    def test_failed_activation_rolls_back_schema8_and_private_directory(self):
        self.engine.db.execute("CREATE TRIGGER reject_track BEFORE INSERT ON media_tracks BEGIN SELECT RAISE(ABORT,'fixture'); END")
        with self.assertRaises(sqlite3.IntegrityError):self.prepare()
        self.assertEqual(self.engine.db.rows('PRAGMA user_version'),[{'user_version':4}])
        self.assertEqual(self.engine.jobs(),[])
        self.assertFalse(list(self.root.glob('DLA-*')))

    def test_second_track_refusal_has_bounded_persistent_refresh_budget(self):
        self.server.modes['audio0.ts']='403'
        job=self.prepare();self.start(job)
        for failures in (1,2):
            wait_for(lambda:self.engine.db.rows("SELECT id FROM files WHERE state='pending' AND next_attempt>0"))
            wait_for(lambda:not self.engine.active)
            self.assertEqual(self.engine.db.rows('SELECT failures FROM media_hls_refresh')[0]['failures'],failures)
            self.engine.close();self.engine=self.open_engine()
            self.engine.db.execute('UPDATE files SET next_attempt=0')
            self.engine.db.execute('UPDATE recovery SET value=0')
            self.engine.start()
        wait_for(lambda:self.engine.get(job['id'])['state']=='failed')
        self.assertEqual(sum(ident=='audio0.ts' for ident,_ in self.server.requests_seen),3)
        self.assertFalse((Path(job['destination'])/'Pair.mkv').exists())
        self.assertTrue(self.engine.db.rows("SELECT id FROM media_segments WHERE track_key='video' AND state='completed'"))
