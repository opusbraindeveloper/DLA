from dataclasses import replace
import random
import os
from pathlib import Path
from fractions import Fraction
import shutil
import subprocess
import tempfile
import struct
import threading
import tracemalloc
import unittest
from unittest.mock import patch

from drive_downloader.media_merge import MediaMergeError
from drive_downloader.media_mp4_composition import composition_bounds, rewrite_composition_summary
from drive_downloader.media_process import WorkerError


def table(runs,version=0,signed=False):
    return bytes([version])+b'\0'*3+struct.pack('>I',len(runs))+b''.join(struct.pack('>Ii' if signed else '>II',*run) for run in runs)


def summary(version=0):return bytes([version])+b'\0'*((44 if version else 24)-1)


class CompositionTests(unittest.TestCase):
    def test_reordered_offsets_and_runs_with_different_boundaries(self):
        result=composition_bounds(table([(3,10),(2,20)]),table([(1,20),(3,-10),(1,0)],1,True))
        self.assertEqual((result.samples,result.decode_duration),(5,70))
        self.assertEqual((result.least_offset,result.greatest_offset,result.first_pts,result.last_pts),(-10,20,0,50))
        encoded=rewrite_composition_summary(summary(),result,presentation_end=70,composition_shift=10)
        self.assertEqual(struct.unpack_from('>5i',encoded,4),(10,-10,20,0,70))

    def test_compressed_algorithm_matches_expanded_oracle(self):
        rng=random.Random(44017)
        for _ in range(100):
            count=rng.randrange(1,100)
            durations=[rng.randrange(1,100) for _ in range(count)]
            offsets=[rng.randrange(-500,500) for _ in range(count)]
            def runs(values):
                result=[]
                for value in values:
                    if result and result[-1][1]==value:result[-1]=(result[-1][0]+1,value)
                    else:result.append((1,value))
                return result
            result=composition_bounds(table(runs(durations)),table(runs(offsets),1,True))
            pts=[];dts=0
            for delta,offset in zip(durations,offsets):pts.append(dts+offset);dts+=delta
            self.assertEqual((result.samples,result.decode_duration,result.least_offset,result.greatest_offset,result.first_pts,result.last_pts),
                             (count,dts,min(offsets),max(offsets),min(pts),max(pts)))

    def test_large_compressed_run_stays_small_and_v1_promotes(self):
        tracemalloc.start()
        try:
            result=composition_bounds(table([(5_000_000,1000)]))
            _,peak=tracemalloc.get_traced_memory()
        finally:tracemalloc.stop()
        self.assertLess(peak,1024*1024)
        self.assertEqual(result.decode_duration,5_000_000_000)
        encoded=rewrite_composition_summary(summary(),result,presentation_end=5_000_000_000,composition_shift=0)
        self.assertEqual(encoded[0],1)
        self.assertEqual(struct.unpack_from('>5q',encoded,4),(0,0,0,0,5_000_000_000))

    def test_ctts_unsigned_v0_and_v1_preservation(self):
        result=composition_bounds(table([(1,1)]),table([(1,2**31)]))
        data=rewrite_composition_summary(summary(),result,presentation_end=2**31+1,composition_shift=0)
        self.assertEqual(data[0],1)
        small=composition_bounds(table([(1,1)]))
        self.assertEqual(rewrite_composition_summary(summary(1),small,presentation_end=1,composition_shift=0)[0],1)

    def test_counts_zero_runs_invalid_tables_and_limits(self):
        for durations,offsets in ((table([]),None),(table([(0,1)]),None),
                                 (table([(1,0)]),None),(table([(5_000_001,1)]),None),
                                 (table([(2,1)]),table([(1,0)])),
                                 (table([(1,1)]),table([(2,0)])),
                                 (table([(1,1)]),table([(0,0)])),
                                 (table([(1,1)]),table([(1,0),(0,0)])),
                                 (table([(1,1)])+b'x',None)):
            with self.subTest(durations=durations,offsets=offsets),self.assertRaises(MediaMergeError):composition_bounds(durations,offsets)
        with self.assertRaises(MediaMergeError):composition_bounds(b'x'*(8*1024*1024+1))
        with self.assertRaises(MediaMergeError):composition_bounds(table([(2,1)]),max_samples=1)

    def test_rewrite_requires_explicit_valid_endpoint_and_buffer_shift(self):
        result=composition_bounds(table([(2,10)]),table([(2,-5)],1,True))
        for end,shift in ((5,5),(20,4),(20,-1),(20,True),(2**63,5)):
            with self.subTest(end=end,shift=shift),self.assertRaises(MediaMergeError):
                rewrite_composition_summary(summary(),result,presentation_end=end,composition_shift=shift)
        for bad in (summary()[:-1],b'\2'+summary()[1:],b'\0\0\0\1'+summary()[4:]):
            with self.assertRaises(MediaMergeError):rewrite_composition_summary(bad,result,presentation_end=20,composition_shift=5)
        with self.assertRaises(MediaMergeError):
            rewrite_composition_summary(summary(),replace(result,samples=True),presentation_end=20,composition_shift=5)

    @unittest.skipUnless(shutil.which('ffmpeg') and shutil.which('ffprobe'),'FFmpeg fixture')
    def test_research_does_not_copy_stale_cslg_after_boundary_transform(self):
        from drive_downloader.media_mp4 import _Reader
        from drive_downloader.media_mp4_relocate import inspect_relocation_source,relocate_movie
        from research.media.dash_cut_decode_probe import edit_fixture_window
        with tempfile.TemporaryDirectory() as directory:
            source=Path(directory)/'source.mp4';tagged=Path(directory)/'tagged.mp4';output=Path(directory)/'output.mp4'
            subprocess.run(['ffmpeg','-v','error','-f','lavfi','-i','testsrc2=size=64x48:rate=10:duration=1',
                '-c:v','libx264','-bf','0',str(source)],check=True,capture_output=True,timeout=15)
            fd=os.open(source,os.O_RDONLY)
            target=os.open(tagged,os.O_CREAT|os.O_EXCL|os.O_RDWR,0o600)
            try:
                snapshot=inspect_relocation_source(fd);reader=_Reader(fd,30,None)
                containers={b'moov',b'trak',b'mdia',b'minf',b'stbl'}
                def rebuild(box):
                    if box.kind in containers:
                        children=reader.children(box);body=b''.join(rebuild(child) for child in children)
                        if box.kind==b'stbl':
                            stts=reader.one(children,b'stts')
                            bounds=composition_bounds(reader.read(stts.payload,stts.end-stts.payload))
                            data=rewrite_composition_summary(summary(),bounds,presentation_end=bounds.decode_duration,composition_shift=0)
                            body+=struct.pack('>I4s',8+len(data),b'cslg')+data
                    else:body=reader.read(box.payload,box.end-box.payload)
                    return struct.pack('>I4s',8+len(body),box.kind)+body
                replacement=rebuild(snapshot.movie)
                relocate_movie(fd,target,snapshot,replacement,max_output_bytes=snapshot.identity[2]+len(replacement))
            finally:os.close(target);os.close(fd)
            result=edit_fixture_window(tagged,output,Fraction(1,10),Fraction(7,10),clamp_discarded=True,discard_before=True)
            self.assertIn('cslg rewrite requires',result['skipped'])
            self.assertFalse(output.exists())

    def test_cancel_timeout_and_invalid_options(self):
        event=threading.Event();event.set()
        with self.assertRaisesRegex(WorkerError,'cancelled'):composition_bounds(table([(1,1)]),cancel_event=event)
        with patch('drive_downloader.media_mp4_composition.time.monotonic',side_effect=[0,2]):
            with self.assertRaisesRegex(WorkerError,'timeout'):composition_bounds(table([(1,1)]),timeout=1)
        for kwargs in ({'timeout':True},{'timeout':10**1000},{'max_samples':True},{'cancel_event':object()}):
            with self.assertRaises(MediaMergeError):composition_bounds(table([(1,1)]),**kwargs)


if __name__=='__main__':unittest.main()
