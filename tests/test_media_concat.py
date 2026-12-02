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

from drive_downloader.media_concat import concat_timelines
from drive_downloader.media_merge import MergeBackend,MediaMergeError
from drive_downloader.media_process import WorkerError


@unittest.skipUnless(shutil.which('ffmpeg') and shutil.which('ffprobe'),'Local FFmpeg dependency absent')
class ConcatTimelineTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory();self.addCleanup(self.temp.cleanup)
        self.root=Path(self.temp.name)
        self.backend=MergeBackend(Path(shutil.which('ffmpeg')),Path(shutil.which('ffprobe')))
        self.left=self.make('left','blue',400);self.right=self.make('right','red',800)
        self.fds=[os.open(self.left,os.O_RDONLY),os.open(self.right,os.O_RDONLY),
                  os.open(self.root/'output.mkv',os.O_CREAT|os.O_RDWR,0o600)]
        for fd in self.fds:self.addCleanup(os.close,fd)

    def make(self,name,color,frequency,size='32x24'):
        path=self.root/(name+'.mkv')
        subprocess.run([str(self.backend.ffmpeg),'-v','error','-f','lavfi','-i',f'color=c={color}:s={size}:r=4',
            '-f','lavfi','-i',f'sine=frequency={frequency}:sample_rate=8000','-t','2',
            '-c:v','libx264','-g','4','-c:a','aac',str(path)],capture_output=True,check=True,timeout=15)
        return path

    def frames(self,path):
        raw=subprocess.check_output([str(self.backend.ffmpeg),'-v','error','-i',str(path),
            '-map','0:v:0','-f','framemd5','-'],timeout=15).decode()
        return [line.rsplit(',',1)[-1].strip() for line in raw.splitlines() if line and not line.startswith('#')]

    def test_real_join_preserves_frame_order_packet_counts_and_monotonic_time(self):
        result=concat_timelines(self.backend,*self.fds,max_output_bytes=1024*1024)
        output=self.root/'output.mkv'
        self.assertEqual(result['sha256'],hashlib.sha256(output.read_bytes()).hexdigest())
        self.assertEqual(self.frames(output),self.frames(self.left)+self.frames(self.right))
        def packets(path):
            return json.loads(subprocess.check_output([str(self.backend.ffprobe),'-v','error',
                '-show_entries','packet=stream_index,pts_time,dts_time,duration_time','-of','json',str(path)],timeout=15))['packets']
        left,right,joined=packets(self.left),packets(self.right),packets(output)
        for index in (0,1):
            times=[float(p['dts_time']) for p in joined if p['stream_index']==index and 'dts_time' in p]
            self.assertEqual(times,sorted(times))
            self.assertEqual(sum(p['stream_index']==index for p in joined),sum(p['stream_index']==index for p in left+right))
        decoded=subprocess.run([str(self.backend.ffmpeg),'-v','error','-xerror','-i',str(output),'-f','null','-'],capture_output=True,timeout=15)
        self.assertEqual(decoded.returncode,0,decoded.stderr.decode())
        def span(rows):
            return max(float(p['pts_time'])+float(p['duration_time']) for p in rows)-min(float(p['pts_time']) for p in rows)
        self.assertAlmostEqual(span(joined),span(left)+span(right),delta=.003)
        self.assertAlmostEqual(span(joined),result['duration_sum'],delta=.003)
        for index in (0,1):
            actual=[float(p['pts_time']) for p in joined if p['stream_index']==index]
            expected=[]
            offset=0
            for rows in (left,right):
                start=min(float(p['pts_time']) for p in rows)
                expected.extend(float(p['pts_time'])-start+offset for p in rows if p['stream_index']==index)
                offset+=span(rows)
            for observed,wanted in zip(actual,expected):
                self.assertAlmostEqual(observed,wanted,delta=.002)
        self.assertFalse(result['transcoded'])

    def test_incompatible_dimensions_rejected_and_output_empty(self):
        different=self.make('different','red',800,'64x48')
        fd=os.open(different,os.O_RDONLY)
        try:
            with self.assertRaisesRegex(MediaMergeError,'media_timeline_incompatible'):
                concat_timelines(self.backend,self.fds[0],fd,self.fds[2],max_output_bytes=1024*1024)
        finally:os.close(fd)
        self.assertEqual(os.fstat(self.fds[2]).st_size,0)

    def test_existing_output_invalid_limits_and_cancel_preserve_inputs(self):
        original=[p.read_bytes() for p in (self.left,self.right)]
        os.write(self.fds[2],b'preserve')
        with self.assertRaises(MediaMergeError):concat_timelines(self.backend,*self.fds,max_output_bytes=1024*1024)
        self.assertEqual((self.root/'output.mkv').read_bytes(),b'preserve')
        os.ftruncate(self.fds[2],0)
        cancel=threading.Event();cancel.set()
        with self.assertRaises(WorkerError) as caught:
            concat_timelines(self.backend,*self.fds,max_output_bytes=1024*1024,cancel_event=cancel)
        self.assertEqual(caught.exception.code,'cancelled')
        self.assertEqual([p.read_bytes() for p in (self.left,self.right)],original)
        with self.assertRaises(MediaMergeError):concat_timelines(self.backend,*self.fds,max_output_bytes=True)

    def test_output_limit_rejects_truncated_success(self):
        with self.assertRaises(MediaMergeError):concat_timelines(self.backend,*self.fds,max_output_bytes=1024)
        self.assertEqual(os.fstat(self.fds[2]).st_size,0)

    def test_only_generated_fd_script_and_restricted_protocols_reach_ffmpeg(self):
        from drive_downloader import media_concat
        original=media_concat.run_worker;calls=[]
        def observed(argv,payload,**kwargs):
            calls.append((argv,payload,kwargs));return original(argv,payload,**kwargs)
        with patch.object(media_concat,'run_worker',side_effect=observed):
            concat_timelines(self.backend,*self.fds,max_output_bytes=1024*1024)
        argv,payload,kwargs=next(call for call in calls if call[0][0]==str(self.backend.ffmpeg))
        self.assertEqual(payload,(f'ffconcat version 1.0\nfile fd:\noption fd {self.fds[0]}\nduration 2.176000\nfile fd:\noption fd {self.fds[1]}\nduration 2.176000\n').encode())
        self.assertEqual(kwargs['pass_fds'],tuple(self.fds))
        self.assertNotIn(str(self.root),' '.join(argv))
        self.assertEqual([argv[i+1] for i,v in enumerate(argv) if v=='-protocol_whitelist'],['pipe,fd','fd'])

    def test_timeout_and_input_mutation_never_publish_partial_output(self):
        with self.assertRaises(WorkerError):
            concat_timelines(self.backend,*self.fds,max_output_bytes=1024*1024,timeout=1e-9)
        self.assertEqual(os.fstat(self.fds[2]).st_size,0)
        from drive_downloader import media_concat
        original=media_concat.run_worker
        def mutate(argv,payload,**kwargs):
            value=original(argv,payload,**kwargs)
            if argv[0]==str(self.backend.ffmpeg):
                with self.left.open('ab') as stream:stream.write(b'changed')
            return value
        with patch.object(media_concat,'run_worker',side_effect=mutate):
            with self.assertRaisesRegex(MediaMergeError,'media_timeline_input_changed'):
                concat_timelines(self.backend,*self.fds,max_output_bytes=1024*1024)
        self.assertEqual(os.fstat(self.fds[2]).st_size,0)

    def test_repeated_join_does_not_accumulate_container_duration_error(self):
        first=concat_timelines(self.backend,*self.fds,max_output_bytes=1024*1024)
        joined=os.open(self.root/'output.mkv',os.O_RDONLY)
        target=os.open(self.root/'twice.mkv',os.O_CREAT|os.O_RDWR,0o600)
        try:
            second=concat_timelines(self.backend,joined,self.fds[0],target,max_output_bytes=1024*1024)
        finally:os.close(joined);os.close(target)
        self.assertAlmostEqual(second['duration_sum'],first['duration_sum']*1.5,delta=.002)
        self.assertEqual(self.frames(self.root/'twice.mkv'),self.frames(self.left)+self.frames(self.right)+self.frames(self.left))

    def test_invalid_packet_timing_is_rejected_in_bounded_parser(self):
        from drive_downloader.media_concat import _packet_span
        for payload in (b'pts_time=N/A|duration_time=1\n',
                        b'pts_time=NaN|duration_time=1\n',
                        b'pts_time=0|duration_time=0\n',
                        b'pts_time=0|duration_time=1',b'x'*4097,b'x'*5000+b'\n'):
            def output(argv,data,**kwargs):kwargs['stdout_handler'](payload)
            with self.subTest(payload=payload[:40]), patch('drive_downloader.media_concat.run_worker',side_effect=output):
                with self.assertRaisesRegex(MediaMergeError,'media_timeline_timestamps_invalid'):
                    _packet_span(self.backend,self.fds[0],5,None)

    def test_output_duration_mismatch_is_never_accepted(self):
        from decimal import Decimal
        from drive_downloader import media_concat
        original=media_concat._packet_span;calls=0
        def altered(*args,**kwargs):
            nonlocal calls
            first,span=original(*args,**kwargs);calls+=1
            return first,span+(Decimal('1') if calls==3 else Decimal('0'))
        with patch.object(media_concat,'_packet_span',side_effect=altered):
            with self.assertRaisesRegex(MediaMergeError,'media_timeline_duration_mismatch'):
                concat_timelines(self.backend,*self.fds,max_output_bytes=1024*1024)
        self.assertEqual(os.fstat(self.fds[2]).st_size,0)
