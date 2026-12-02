import hashlib
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import threading
import unittest
from unittest.mock import patch

from drive_downloader.media_merge import MergeBackend, MediaMergeError
from drive_downloader.media_mp4 import _Reader
from drive_downloader.media_mp4_decode import verify_mp4_decode
from drive_downloader.media_process import WorkerError


@unittest.skipUnless(sys.platform.startswith('linux') and shutil.which('ffmpeg') and shutil.which('ffprobe'),'Linux and FFmpeg fixture dependency')
class MP4DecodeTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory();self.addCleanup(self.temp.cleanup)
        self.path=Path(self.temp.name)/'source.mp4'
        self.backend=MergeBackend(Path(shutil.which('ffmpeg')),Path(shutil.which('ffprobe')))
        subprocess.run([str(self.backend.ffmpeg),'-v','error','-f','lavfi','-i','testsrc2=size=64x48:rate=10:duration=1',
            '-f','lavfi','-i','sine=sample_rate=48000:duration=1','-c:v','libx264','-bf','3','-c:a','aac','-shortest',str(self.path)],
            check=True,capture_output=True,timeout=15)
        self.fd=os.open(self.path,os.O_RDONLY);self.addCleanup(os.close,self.fd)

    def test_real_decode_receipt_hash_position_and_no_new_files(self):
        before=self.path.read_bytes();os.lseek(self.fd,17,os.SEEK_SET)
        result=verify_mp4_decode(self.backend,self.fd)
        self.assertEqual(result['source_sha256'],hashlib.sha256(before).hexdigest())
        self.assertTrue(result['audio_video_decode_completed']);self.assertTrue(result['edit_lists_ignored'])
        self.assertEqual(os.lseek(self.fd,0,os.SEEK_CUR),17)
        self.assertEqual(self.path.read_bytes(),before)
        self.assertEqual(list(self.path.parent.iterdir()),[self.path])

    def test_corrupt_coded_media_fails_and_preserves_position(self):
        reader=_Reader(self.fd,30,None)
        mdat=reader.one(tuple(reader.boxes(0,reader.size,top=True)),b'mdat')
        with self.path.open('r+b') as stream:
            stream.seek(mdat.payload);stream.write(b'\xff'*(mdat.end-mdat.payload))
        os.lseek(self.fd,9,os.SEEK_SET)
        with self.assertRaises(WorkerError):verify_mp4_decode(self.backend,self.fd)
        self.assertEqual(os.lseek(self.fd,0,os.SEEK_CUR),9)

    def test_cancel_timeout_memory_and_invalid_arguments(self):
        event=threading.Event();event.set()
        with self.assertRaisesRegex(WorkerError,'cancelled'):verify_mp4_decode(self.backend,self.fd,cancel_event=event)
        with self.assertRaisesRegex(WorkerError,'timeout'):verify_mp4_decode(self.backend,self.fd,timeout=.000001)
        with self.assertRaises(WorkerError):verify_mp4_decode(self.backend,self.fd,memory_limit_bytes=4096)
        for kwargs in ({'timeout':True},{'timeout':10**1000},{'memory_limit_bytes':True},{'cancel_event':object()}):
            with self.subTest(kwargs=kwargs),self.assertRaises(MediaMergeError):verify_mp4_decode(self.backend,self.fd,**kwargs)

    def test_source_change_during_worker_is_rejected(self):
        def mutate(*args,**kwargs):
            with self.path.open('ab') as stream:stream.write(b'x')
            return b''
        with patch('drive_downloader.media_mp4_decode.run_worker',side_effect=mutate):
            with self.assertRaisesRegex(MediaMergeError,'source_changed'):verify_mp4_decode(self.backend,self.fd)

    def test_fixed_local_input_options_and_resource_budget(self):
        with patch('drive_downloader.media_mp4_decode.run_worker',return_value=b'') as worker:
            verify_mp4_decode(self.backend,self.fd,memory_limit_bytes=256*1024*1024)
        argv=worker.call_args.args[0]
        self.assertEqual(argv[argv.index('-protocol_whitelist')+1],'fd')
        self.assertEqual(argv[argv.index('-ignore_editlist')+1],'1')
        self.assertEqual(argv[argv.index('-enable_drefs')+1],'0')
        self.assertEqual(worker.call_args.kwargs['pass_fds'],(self.fd,))
        self.assertEqual(worker.call_args.kwargs['memory_limit_bytes'],256*1024*1024)


if __name__=='__main__':unittest.main()
