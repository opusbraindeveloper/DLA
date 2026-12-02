import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import threading
import unittest
from decimal import Decimal
from urllib.parse import urlsplit

from drive_downloader.media_hls import HLSPlan,HLSSegment,HLSResource,HLSPlanError,parse_media_playlist
from drive_downloader.media_hls_assembly import stage_hls
from drive_downloader.media_merge import MergeBackend,MediaMergeError,remux_track,probe_tracks
from drive_downloader.media_process import WorkerError


class StageHLSTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory();self.addCleanup(self.temp.cleanup)
        self.root=Path(self.temp.name)
        self.first=HLSResource('https://example.org/a');self.second=HLSResource('https://example.org/b')
        self.plan=HLSPlan(4,(HLSSegment(0,Decimal(4),self.first,None,0),HLSSegment(1,Decimal(4),self.second,None,0)))
        self.descriptors={}
        for index,resource in enumerate((self.first,self.second)):
            path=self.root/str(index);path.write_bytes(bytes([index+1])*100)
            fd=os.open(path,os.O_RDONLY);self.addCleanup(os.close,fd)
            self.descriptors[resource]=(fd,hashlib.sha256(path.read_bytes()).hexdigest())
        self.output=os.open(self.root/'stage',os.O_CREAT|os.O_RDWR,0o600);self.addCleanup(os.close,self.output)

    def test_ordered_verified_staging_and_receipt(self):
        result=stage_hls(self.plan,self.descriptors,self.output,max_bytes=1000)
        expected=bytes([1])*100+bytes([2])*100
        self.assertEqual((self.root/'stage').read_bytes(),expected)
        self.assertEqual(result,{'bytes':200,'sha256':hashlib.sha256(expected).hexdigest()})

    def test_changed_resource_discards_unpublished_staging(self):
        (self.root/'1').write_bytes(b'changed')
        with self.assertRaisesRegex(HLSPlanError,'resource_changed'):
            stage_hls(self.plan,self.descriptors,self.output,max_bytes=1000)
        self.assertEqual(os.fstat(self.output).st_size,0)
        self.assertEqual((self.root/'1').read_bytes(),b'changed')

    def test_limit_and_cancellation_leave_empty_output(self):
        with self.assertRaisesRegex(HLSPlanError,'limit_exceeded'):
            stage_hls(self.plan,self.descriptors,self.output,max_bytes=100)
        cancel=threading.Event();cancel.set()
        with self.assertRaises(WorkerError) as caught:
            stage_hls(self.plan,self.descriptors,self.output,max_bytes=1000,cancel_event=cancel)
        self.assertEqual(caught.exception.code,'cancelled')
        self.assertEqual(os.fstat(self.output).st_size,0)

    def test_existing_output_is_preserved(self):
        os.write(self.output,b'preserve')
        with self.assertRaises(MediaMergeError):stage_hls(self.plan,self.descriptors,self.output,max_bytes=1000)
        self.assertEqual((self.root/'stage').read_bytes(),b'preserve')

    def test_discontinuity_or_changed_init_requires_timeline_assembler(self):
        for last in (HLSSegment(1,Decimal(4),self.second,None,1),HLSSegment(1,Decimal(4),self.second,self.first,0)):
            plan=HLSPlan(4,(self.plan.segments[0],last))
            with self.assertRaisesRegex(HLSPlanError,'discontinuous_assembly_pending'):
                stage_hls(plan,self.descriptors,self.output,max_bytes=1000)
        self.assertEqual(os.fstat(self.output).st_size,0)

    def test_shared_initialization_is_written_only_once(self):
        plan=HLSPlan(4,tuple(HLSSegment(n,Decimal(4),self.second,self.first,0) for n in (0,1)))
        stage_hls(plan,self.descriptors,self.output,max_bytes=1000)
        self.assertEqual((self.root/'stage').read_bytes(),bytes([1])*100+bytes([2])*200)


@unittest.skipUnless(shutil.which('ffmpeg') and shutil.which('ffprobe'),'Local FFmpeg fixture dependency absent')
class RealHLSAssemblyTests(unittest.TestCase):
    def test_real_ts_and_fmp4_stream_copy_preserves_all_video_frames(self):
        backend=MergeBackend(Path(shutil.which('ffmpeg')),Path(shutil.which('ffprobe')))
        for kind in ('mpegts','fmp4'):
            with self.subTest(kind=kind),tempfile.TemporaryDirectory() as temporary:
                root=Path(temporary)
                subprocess.run([str(backend.ffmpeg),'-hide_banner','-loglevel','error',
                    '-f','lavfi','-i','color=c=blue:s=32x24:r=4','-f','lavfi','-i',
                    'sine=frequency=400:sample_rate=8000','-t','4','-c:v','libx264','-g','4','-c:a','aac',
                    '-f','hls','-hls_time','1','-hls_list_size','0','-hls_segment_type',kind,str(root/'index.m3u8')],
                    check=True,capture_output=True,timeout=20)
                plan=parse_media_playlist((root/'index.m3u8').read_bytes(),'https://fixture.example/index.m3u8')
                descriptors={};opened=[]
                try:
                    for segment in plan.segments:
                        for resource in (segment.initialization,segment.resource):
                            if resource is None or resource in descriptors:continue
                            path=root/Path(urlsplit(resource.url).path).name
                            fd=os.open(path,os.O_RDONLY);opened.append(fd)
                            descriptors[resource]=(fd,hashlib.sha256(path.read_bytes()).hexdigest())
                    output=os.open(root/'stage',os.O_CREAT|os.O_RDWR,0o600);opened.append(output)
                    staged=stage_hls(plan,descriptors,output,max_bytes=1024*1024)
                    self.assertGreater(staged['bytes'],0)
                    source=os.open(root/'stage',os.O_RDONLY);opened.append(source)
                    final=os.open(root/'result.mkv',os.O_CREAT|os.O_RDWR,0o600);opened.append(final)
                    receipt=remux_track(backend,source,final,max_output_bytes=1024*1024)
                    self.assertFalse(receipt['transcoded'])
                    self.assertEqual(receipt['sha256'],hashlib.sha256((root/'result.mkv').read_bytes()).hexdigest())
                    probe=os.open(root/'result.mkv',os.O_RDONLY);opened.append(probe)
                    self.assertEqual(probe_tracks(backend,probe),[('video','h264'),('audio','aac')])
                    result=json.loads(subprocess.check_output([str(backend.ffprobe),'-v','error','-count_frames',
                        '-select_streams','v:0','-show_entries','stream=nb_read_frames','-of','json',str(root/'result.mkv')]))
                    self.assertEqual(result['streams'][0]['nb_read_frames'],'16')
                finally:
                    for fd in opened:os.close(fd)

    def test_cancelled_remux_cleans_owned_output(self):
        # Use a valid local video from the established merge fixture.
        from tests import test_media_merge as fixture
        case=fixture.MediaMergeTests();case.setUp()
        try:
            cancel=threading.Event();cancel.set()
            with self.assertRaises(WorkerError) as caught:
                remux_track(case.backend,case.video,case.output,max_output_bytes=1024*1024,cancel_event=cancel)
            self.assertEqual(caught.exception.code,'cancelled')
            self.assertEqual(os.fstat(case.output).st_size,0)
        finally:case.doCleanups()


    def test_remux_timeout_limit_and_existing_output(self):
        from tests import test_media_merge as fixture
        case=fixture.MediaMergeTests();case.setUp()
        try:
            with self.assertRaises(WorkerError):
                remux_track(case.backend,case.audio,case.output,max_output_bytes=1024*1024,timeout=.0000001)
            self.assertEqual(os.fstat(case.output).st_size,0)
            with self.assertRaises((MediaMergeError,WorkerError)):
                remux_track(case.backend,case.audio,case.output,max_output_bytes=1024)
            self.assertEqual(os.fstat(case.output).st_size,0)
            os.write(case.output,b'preserve')
            with self.assertRaises(MediaMergeError):
                remux_track(case.backend,case.audio,case.output,max_output_bytes=1024*1024)
            self.assertEqual(os.pread(case.output,8,0),b'preserve')
        finally:case.doCleanups()


class BoundedDescriptorTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory();self.addCleanup(self.temp.cleanup)
        self.root=Path(self.temp.name);self.resource=HLSResource('https://example.org/a')
        self.plan=HLSPlan(4,(HLSSegment(0,Decimal(4),self.resource,None,0),))
        self.path=self.root/'segment';self.path.write_bytes(b'fixture')
        self.bindings=[({'path':'segment','state':'completed','local_hash':hashlib.sha256(b'fixture').hexdigest()},self.resource)]
        self.output=os.open(self.root/'stage',os.O_CREAT|os.O_RDWR,0o600);self.addCleanup(os.close,self.output)

    def test_safe_root_opener_rejects_symlink_and_preserves_target(self):
        from drive_downloader.storage import SafeRoot
        from drive_downloader.media_hls_assembly import local_resource_opener
        target=self.root/'target';self.path.rename(target);self.path.symlink_to(target)
        with SafeRoot(self.root) as root,self.assertRaises(OSError):
            stage_hls(self.plan,local_resource_opener(root,self.bindings),self.output,max_bytes=100)
        self.assertEqual(target.read_bytes(),b'fixture')
        self.assertTrue(self.path.is_symlink())

    def test_missing_completion_receipt_prevents_staging(self):
        from drive_downloader.storage import SafeRoot
        from drive_downloader.media_hls_assembly import local_resource_opener
        self.bindings[0][0]['state']='pending'
        with SafeRoot(self.root) as root,self.assertRaisesRegex(HLSPlanError,'resource_missing'):
            stage_hls(self.plan,local_resource_opener(root,self.bindings),self.output,max_bytes=100)
        self.assertEqual(os.fstat(self.output).st_size,0)

    def test_same_bytes_replacement_between_passes_is_rejected(self):
        from drive_downloader.storage import SafeRoot
        from drive_downloader.media_hls_assembly import local_resource_opener
        from contextlib import contextmanager
        count=0
        with SafeRoot(self.root) as root:
            original=local_resource_opener(root,self.bindings)
            @contextmanager
            def replacing(resource):
                nonlocal count
                count+=1
                if count==2:
                    self.path.rename(self.root/'preserved-original');self.path.write_bytes(b'fixture')
                with original(resource) as pair:yield pair
            with self.assertRaisesRegex(HLSPlanError,'resource_changed'):
                stage_hls(self.plan,replacing,self.output,max_bytes=100)
        self.assertEqual(os.fstat(self.output).st_size,0)
        self.assertEqual((self.root/'preserved-original').read_bytes(),b'fixture')

    def test_cancel_during_reopen_closes_resource(self):
        from drive_downloader.storage import SafeRoot
        from drive_downloader.media_hls_assembly import local_resource_opener
        from contextlib import contextmanager
        cancel=threading.Event();seen=[];count=0
        with SafeRoot(self.root) as root:
            original=local_resource_opener(root,self.bindings)
            @contextmanager
            def cancelling(resource):
                nonlocal count
                count+=1
                with original(resource) as pair:
                    seen.append(pair[0])
                    if count==2:cancel.set()
                    yield pair
            with self.assertRaises(WorkerError):
                stage_hls(self.plan,cancelling,self.output,max_bytes=100,cancel_event=cancel)
            with self.assertRaises(OSError):os.fstat(seen[-1])
        self.assertEqual(os.fstat(self.output).st_size,0)

    def test_thousand_resources_under_32_descriptor_process_limit(self):
        source=Path(__file__).resolve().parents[1]
        code=r"""
import hashlib,json,os,resource,sys
from decimal import Decimal
from pathlib import Path
sys.path.insert(0,sys.argv[1])
from drive_downloader.storage import SafeRoot
from drive_downloader.media_hls import HLSPlan,HLSSegment,HLSResource
from drive_downloader.media_hls_assembly import stage_hls,local_resource_opener
root=Path(sys.argv[2]);segments=[];bindings=[]
resource.setrlimit(resource.RLIMIT_NOFILE,(32,resource.getrlimit(resource.RLIMIT_NOFILE)[1]))
for index in range(1000):
 path=root/str(index);data=str(index).encode();path.write_bytes(data)
 ref=HLSResource('https://example.org/'+str(index))
 segments.append(HLSSegment(index,Decimal(1),ref,None,0))
 bindings.append(({'path':str(index),'state':'completed','local_hash':hashlib.sha256(data).hexdigest()},ref))
fd=os.open(root/'result',os.O_CREAT|os.O_RDWR,0o600)
try:
 with SafeRoot(root) as safe:
  receipt=stage_hls(HLSPlan(1,tuple(segments)),local_resource_opener(safe,bindings),fd,max_bytes=10000)
finally:os.close(fd)
expected=b''.join(str(index).encode() for index in range(1000))
assert (root/'result').read_bytes()==expected
assert receipt['sha256']==hashlib.sha256(expected).hexdigest()
print(json.dumps({'resources':1000,'fd_limit':32,'bytes':len(expected)}))
"""
        result=subprocess.run([__import__('sys').executable,'-I','-c',code,str(source),str(self.root)],
                              capture_output=True,text=True,timeout=20)
        self.assertEqual(result.returncode,0,result.stderr)
        self.assertEqual(json.loads(result.stdout),{'resources':1000,'fd_limit':32,'bytes':2890})
