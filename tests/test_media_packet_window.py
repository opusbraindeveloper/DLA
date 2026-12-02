from fractions import Fraction
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import threading
import unittest
from unittest.mock import patch

from drive_downloader.media_merge import MergeBackend, MediaMergeError
from drive_downloader.media_packet_window import probe_packet_window
from drive_downloader.media_process import WorkerError


class PacketWindowTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory();self.addCleanup(self.temp.cleanup)
        self.path=Path(self.temp.name)/'input';self.path.write_bytes(b'owned input')
        self.fd=os.open(self.path,os.O_RDONLY);self.addCleanup(os.close,self.fd)
        self.backend=MergeBackend(Path('/usr/bin/ffmpeg'),Path('/usr/bin/ffprobe'))
        self.metadata={'streams':[{'index':0,'codec_type':'video','time_base':'1/90000'}]}
        self.body=b'stream_index=0|pts=0|duration=3000|flags=K__\nstream_index=0|pts=3000|duration=3000|flags=___\n'

    def probe(self,start=0,end=Fraction(1,15),body=None,after=None):
        def worker(argv,payload,**kw):
            self.assertEqual(kw['pass_fds'],(self.fd,))
            self.assertIn('fd:',argv)
            self.assertGreater(kw['timeout'],0)
            if 'stdout_handler' not in kw:return json.dumps(self.metadata).encode()
            data=self.body if body is None else body
            # Exercise every field and line split across worker chunks.
            for byte in data:kw['stdout_handler'](bytes([byte]))
            if after:after()
            return b''
        with patch('drive_downloader.media_packet_window.run_worker',side_effect=worker):
            return probe_packet_window(self.backend,self.fd,start,end)

    def test_exact_rational_bounds_and_key_flag(self):
        item,=self.probe()
        self.assertTrue(item.packet_aligned);self.assertTrue(item.keyframe_at_start)
        self.assertEqual(item.source_end,Fraction(1,15));self.assertEqual(item.packets,2)
        self.assertEqual(item.time_base,Fraction(1,90000))

    def test_crossing_bounds_are_not_rounded(self):
        item,=self.probe(Fraction(1,90001),Fraction(1,20))
        self.assertEqual((item.crossing_start,item.crossing_end),(1,1))
        self.assertEqual(item.intersecting_packets,2);self.assertFalse(item.packet_aligned)

    def test_reordered_pts_and_negative_preroll(self):
        body=b'stream_index=0|pts=3000|duration=3000|flags=___\nstream_index=0|pts=-3000|duration=3000|flags=KD_|\nstream_index=0|pts=0|duration=3000|flags=___\n'
        item,=self.probe(body=body)
        self.assertEqual(item.source_start,Fraction(-1,30))
        self.assertTrue(item.packet_aligned);self.assertFalse(item.keyframe_at_start)
        self.assertEqual(item.intersecting_packets,2)

    def test_malformed_packets_rejected(self):
        for body in (self.body.replace(b'3000',b'N/A'),self.body.replace(b'duration=3000',b'duration=0'),
                     self.body.replace(b'pts=0',b'pts=0|pts=1'),self.body[:-1],b'x'*4097,
                     self.body.replace(b'stream_index=0',b'stream_index=9'),b''):
            with self.subTest(body=body[:80]),self.assertRaisesRegex(MediaMergeError,'media_window_packet_invalid'):
                self.probe(body=body)

    def test_invalid_stream_metadata_rejected(self):
        for base in ('0/1','1/0','N/A','1/9223372036854775808'):
            self.metadata['streams'][0]['time_base']=base
            with self.subTest(base=base),self.assertRaisesRegex(MediaMergeError,'probe_invalid'):self.probe()

    def test_input_change_rejected(self):
        with self.assertRaisesRegex(MediaMergeError,'input_changed'):
            self.probe(after=lambda:self.path.write_bytes(b'changed input size'))

    def test_invalid_arguments_and_cancellation_before_worker(self):
        with patch('drive_downloader.media_packet_window.run_worker') as worker:
            for start,end,timeout in ((True,1,30),(0.0,1,30),(1,1,30),(0,1,10**400),(0,1,0)):
                with self.subTest(start=start,end=end,timeout=timeout),self.assertRaises(MediaMergeError):
                    probe_packet_window(self.backend,self.fd,start,end,timeout=timeout)
            cancel=threading.Event();cancel.set()
            with self.assertRaisesRegex(WorkerError,'cancelled'):
                probe_packet_window(self.backend,self.fd,0,1,cancel_event=cancel)
            worker.assert_not_called()

    @unittest.skipUnless(shutil.which('ffmpeg') and shutil.which('ffprobe'),'Local FFmpeg absent')
    def test_real_b_frames_and_aac_exact_ticks(self):
        source=Path(self.temp.name)/'fixture.mp4'
        subprocess.run(['ffmpeg','-hide_banner','-loglevel','error','-f','lavfi','-i',
            'testsrc2=size=64x48:rate=30:duration=2','-f','lavfi','-i',
            'sine=frequency=440:sample_rate=48000:duration=2','-c:v','libx264',
            '-preset','ultrafast','-g','30','-bf','3','-c:a','aac','-shortest',str(source)],
            check=True,capture_output=True,timeout=20)
        fd=os.open(source,os.O_RDONLY)
        try:
            backend=MergeBackend(Path(shutil.which('ffmpeg')),Path(shutil.which('ffprobe')))
            result=probe_packet_window(backend,fd,Fraction(37,100),Fraction(143,100))
            self.assertEqual([s.kind for s in result],['video','audio'])
            self.assertEqual(result[0].packets,60)
            for stream in result:
                self.assertFalse(stream.packet_aligned)
                self.assertEqual((stream.crossing_start,stream.crossing_end),(1,1))
            self.assertEqual(result[0].source_end,2)
            self.assertEqual(result[1].time_base,Fraction(1,48000))
        finally:os.close(fd)
