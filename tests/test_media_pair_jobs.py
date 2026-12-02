import hashlib
import json
import os
from pathlib import Path
import shutil
import threading
import unittest
from unittest.mock import patch

from tests.legacy_storage import legacy_storage_source
from drive_downloader.engine import Engine
from drive_downloader.errors import AppError
from drive_downloader.http_transport import PinnedHTTPClient
from drive_downloader.media_catalog import MediaItem, MediaSelection
from drive_downloader.media_reference import DirectMediaReference
from drive_downloader.media_service import MediaBackend
from drive_downloader.providers import ProviderRegistry
from drive_downloader.media_merge import probe_tracks
from tests import test_media_merge as merge_fixture
from tests.test_engine import TransferServer, wait_for


@unittest.skipUnless(shutil.which('ffmpeg') and shutil.which('ffprobe'), 'Local FFmpeg fixture dependency absent')
class MediaPairJobTests(unittest.TestCase):
    def setUp(self):
        merge_fixture.MediaMergeTests.setUp(self)
        self.server = TransferServer()
        self.server.payloads['video']=(self.root/'video.mkv').read_bytes()
        self.server.payloads['audio']=(self.root/'audio.wav').read_bytes()
        self.thread=threading.Thread(target=self.server.serve_forever,daemon=True);self.thread.start()
        pinned=PinnedHTTPClient(allow_private=True,allowed_ports=(self.server.server_port,))
        class FixtureClient:
            def open(inner,url,headers=None):
                self.assertTrue(url.startswith('http://127.0.0.1/file?'))
                return pinned.open(url.replace('127.0.0.1/',f'127.0.0.1:{self.server.server_port}/'),headers=headers)
        self.client=FixtureClient()
        self.catalog=MediaItem.from_extractor({'extractor_key':'Generic','id':'pair','title':'Pair','formats':[
            {'format_id':'video','ext':'mkv','protocol':'https','vcodec':'ffv1','acodec':'none'},
            {'format_id':'audio','ext':'wav','protocol':'https','vcodec':'none','acodec':'pcm_s16le'}]})
        self.selection=MediaSelection('Generic','pair','combined',('audio','video'))
        self.extraction=MediaBackend(Path('/trusted/backend.whl'))
        self.engine=self.open_engine()
        draft=self.engine.media_drafts.create('https://page.example/pair',self.catalog)
        self.draft=self.engine.media_drafts.select(draft['id'],self.selection,expected_revision=1)
        self.resolver=patch('drive_downloader.media_provider.resolve_direct',side_effect=self.resolve).start()
        self.addCleanup(patch.stopall)

    def open_engine(self):
        return Engine(self.root/'jobs.db',ProviderRegistry(http_client=self.client),
                      media_backend=self.extraction,media_merge_backend=self.backend)

    def resolve(self,page,selection,**kwargs):
        self.assertEqual(selection,self.selection)
        ident=kwargs['format_id']
        return DirectMediaReference(self.catalog,selection,f'http://127.0.0.1/file?id={ident}&token=TEMPORARY',ident)

    def tearDown(self):
        self.engine.close()
        self.server.shutdown();self.server.server_close();self.thread.join(3)

    def activate(self):
        return self.engine.activate_media(self.draft['id'],self.draft['revision'],str(self.root))

    def start(self,job):
        self.engine.start();self.engine.action(job['id'],'start')

    def test_pair_publishes_one_local_assembly_without_exposing_private_tracks(self):
        job=self.activate()
        plan=self.engine.download_plan(job['id']).to_dict()
        self.assertEqual(len(plan['items']),1)
        self.assertNotIn('.gdd-',json.dumps(plan))
        self.assertEqual(self.engine.db.rows('PRAGMA user_version'),[{'user_version':6}])
        self.start(job)
        wait_for(lambda:self.engine.get(job['id'])['state']=='completed')
        row=self.engine.db.rows('SELECT * FROM files')[0]
        self.assertEqual(row['verification'],'local-assembly')
        self.assertEqual(len(self.engine.files(job['id'])['items']),1)
        final=Path(job['destination'])/'Pair.mkv'
        self.assertEqual(hashlib.sha256(final.read_bytes()).hexdigest(),row['local_hash'])
        fd=os.open(final,os.O_RDONLY)
        try:self.assertEqual(probe_tracks(self.backend,fd),[('video','ffv1'),('audio','pcm_s16le')])
        finally:os.close(fd)
        self.assertFalse(list(Path(job['destination']).glob('.gdd-*')))
        with self.engine.db.mutex:
            self.assertNotIn('TEMPORARY','\n'.join(self.engine.db.conn.iterdump()))
        self.assertEqual([r[0] for r in self.server.requests_seen],['video','audio'])

    def failed_audio(self):
        self.server.modes['audio']='503'
        job=self.activate();self.start(job)
        def pending_retry():
            return self.engine.db.rows("SELECT id,next_attempt FROM files WHERE job_id=? "
                                       "AND state='pending' AND next_attempt>0", (job['id'],))

        retry=wait_for(pending_retry)
        self.engine.close()
        self.server.modes['audio']='normal'
        self.engine=self.open_engine()
        self.assertEqual(pending_retry(),retry)
        self.engine.db.execute('UPDATE files SET next_attempt=0 WHERE id=?',(retry[0]['id'],))
        self.engine.db.execute('UPDATE recovery SET value=0 WHERE key=?',(self.engine._provider_key(job),))
        return job

    def test_restart_reuses_completed_video_after_audio_failure(self):
        job=self.failed_audio()
        self.engine.start()
        wait_for(lambda:self.engine.get(job['id'])['state']=='completed')
        self.assertEqual(sum(ident=='video' for ident,_ in self.server.requests_seen),1)
        self.assertEqual(sum(ident=='audio' for ident,_ in self.server.requests_seen),2)
        self.assertFalse(list(Path(job['destination']).glob('.gdd-*')))

    def test_changed_saved_track_is_rejected_without_overwrite(self):
        job=self.failed_audio()
        video=self.engine.db.rows('SELECT * FROM media_tracks WHERE ordinal=0')[0]
        staged=Path(job['destination'])/video['path'];staged.write_bytes(b'changed')
        self.engine.start()
        wait_for(lambda:self.engine.get(job['id'])['state']=='failed')
        self.assertEqual(staged.read_bytes(),b'changed')
        self.assertFalse((Path(job['destination'])/'Pair.mkv').exists())

    def test_missing_merge_backend_prevents_activation(self):
        self.engine.media.merge_backend=None
        with self.assertRaises(AppError):self.activate()
        self.assertEqual(self.engine.jobs(),[])
        self.assertFalse(list(self.root.glob('DLA-*')))

    def interrupt_after_publication(self):
        import drive_downloader.storage as storage_module
        original=storage_module.publish_noreplace
        def fail_after(parent,part,final):
            moved=original(parent,part,final)
            if final=='Pair.mkv':raise RuntimeError('fixture publication interruption')
            return moved
        job=self.activate()
        with patch.object(storage_module,'publish_noreplace',side_effect=fail_after):
            self.start(job)
            wait_for(lambda:self.engine.get(job['id'])['state']=='failed')
        return job

    def recover_published(self, job):
        expected=(Path(job['destination'])/'Pair.mkv').read_bytes()
        self.engine.close();self.engine=self.open_engine()
        with patch('drive_downloader.media_merge.merge_tracks',side_effect=AssertionError('must not merge again')):
            self.engine.start();self.engine.action(job['id'],'retry')
            wait_for(lambda:self.engine.get(job['id'])['state']=='completed')
        self.assertEqual((Path(job['destination'])/'Pair.mkv').read_bytes(),expected)
        self.assertEqual(len(self.server.requests_seen),2)

    def test_failure_after_final_publication_recovers_using_receipt(self):
        job=self.interrupt_after_publication()
        self.recover_published(job)
        wait_for(lambda:not self.engine.active)
        self.assertFalse(list(Path(job['destination']).glob('.gdd-*')))

    def test_recovery_retains_changed_track(self):
        job=self.interrupt_after_publication()
        track=Path(job['destination'])/'.gdd-media-1/track-0'
        track.write_bytes(b'user modification')
        self.recover_published(job)
        wait_for(lambda:not self.engine.active)
        self.assertEqual(track.read_bytes(),b'user modification')

    def test_recovery_retains_same_bytes_replacement(self):
        job=self.interrupt_after_publication()
        track=Path(job['destination'])/'.gdd-media-1/track-0'
        original=track.with_name('kept-original')
        track.rename(original);track.write_bytes(original.read_bytes())
        self.recover_published(job)
        wait_for(lambda:not self.engine.active)
        self.assertEqual(track.read_bytes(),original.read_bytes())

    def test_recovery_does_not_follow_track_symlink(self):
        job=self.interrupt_after_publication()
        track=Path(job['destination'])/'.gdd-media-1/track-0'
        external=self.root/'external';external.write_bytes(b'preserve')
        track.unlink();track.symlink_to(external)
        self.recover_published(job)
        wait_for(lambda:not self.engine.active)
        self.assertTrue(track.is_symlink())
        self.assertEqual(external.read_bytes(),b'preserve')

    def test_recovery_retains_hardlinked_track(self):
        job=self.interrupt_after_publication()
        track=Path(job['destination'])/'.gdd-media-1/track-0'
        external=self.root/'external';os.link(track,external)
        self.recover_published(job)
        wait_for(lambda:not self.engine.active)
        self.assertTrue(track.exists())
        self.assertEqual(track.read_bytes(),external.read_bytes())

    def test_recovery_without_receipts_retains_tracks(self):
        job=self.interrupt_after_publication()
        self.engine.db.execute('DELETE FROM media_track_receipts')
        self.recover_published(job)
        wait_for(lambda:not self.engine.active)
        self.assertEqual(len(list(Path(job['destination']).glob('.gdd-media-*/track-*'))),2)

    def test_recovery_preserves_unknown_private_directory_entries(self):
        job=self.interrupt_after_publication()
        extra=Path(job['destination'])/'.gdd-media-1/user.txt';extra.write_bytes(b'preserve')
        self.recover_published(job)
        wait_for(lambda:not self.engine.active)
        self.assertEqual(extra.read_bytes(),b'preserve')
        self.assertFalse(list(extra.parent.glob('track-*')))

    def test_pause_during_resolution_keeps_pending_intent(self):
        from drive_downloader.media_discovery import MediaDiscoveryError
        started=threading.Event()
        def slow(page,selection,**options):
            import time
            started.set()
            while not options['cancel_event'].is_set(): time.sleep(.01)
            raise MediaDiscoveryError('media_worker_cancelled')
        job=self.activate()
        with patch('drive_downloader.media_provider.resolve_direct',side_effect=slow):
            self.start(job);self.assertTrue(started.wait(3))
            self.engine.action(job['id'],'pause')
            wait_for(lambda:not self.engine.active)
            self.assertEqual(self.engine.db.rows('SELECT state FROM files')[0]['state'],'pending')
        self.engine.action(job['id'],'resume')
        wait_for(lambda:self.engine.get(job['id'])['state']=='completed')

    def test_track_insert_failure_rolls_back_schema_and_activation(self):
        import sqlite3
        self.engine.db.execute("CREATE TRIGGER reject_track BEFORE INSERT ON media_tracks BEGIN SELECT RAISE(ABORT, 'fixture'); END")
        with self.assertRaises(sqlite3.IntegrityError):self.activate()
        self.assertEqual(self.engine.db.rows('PRAGMA user_version'),[{'user_version':4}])
        for table in ('jobs','files','folders','media_jobs','media_tracks'):
            self.assertEqual(self.engine.db.rows('SELECT * FROM '+table),[])
        self.assertFalse(list(self.root.glob('DLA-*')))

    def test_single_track_activation_does_not_downgrade_schema6(self):
        self.activate()
        self.draft=self.engine.media_drafts.select(self.draft['id'],MediaSelection('Generic','pair','video',('video',)),expected_revision=2)
        self.activate()
        self.assertEqual(self.engine.db.rows('PRAGMA user_version'),[{'user_version':6}])
        self.assertEqual(len(self.engine.jobs()),2)

    def test_previous_schema5_engine_rejects_pair_database(self):
        import subprocess,sys
        self.activate()
        source=legacy_storage_source('55b9aa5')
        path=self.root/'previous.py';path.write_text(source)
        self.engine.close()
        code="ns={'__package__':'drive_downloader'};exec(compile(open(%r).read(),'previous','exec'),ns);ns['Database'](%r)" % (str(path),str(self.root/'jobs.db'))
        try:result=subprocess.run([sys.executable,'-c',code],capture_output=True,text=True)
        finally:self.engine=self.open_engine()
        self.assertNotEqual(result.returncode,0)
        self.assertIn('Base de datos de una versión posterior',result.stderr)

    def test_startup_reconciles_completed_pair_without_resolving(self):
        job=self.activate()
        with patch.object(self.engine,'_cleanup_media_tracks'):
            self.start(job)
            wait_for(lambda:self.engine.get(job['id'])['state']=='completed')
            wait_for(lambda:not self.engine.active)
        paths=[Path(job['destination'])/r['path'] for r in self.engine.db.rows('SELECT path FROM media_tracks')]
        self.assertTrue(all(p.exists() for p in paths))
        self.engine.close();self.engine=self.open_engine()
        self.resolver.side_effect=AssertionError('unexpected resolution')
        count=len(self.server.requests_seen)
        self.engine.start();self.engine.cleanup_future.result(timeout=10)
        self.assertFalse(any(p.exists() for p in paths))
        self.assertEqual(len(self.server.requests_seen),count)
        self.assertEqual(self.engine.get(job['id'])['state'],'completed')
