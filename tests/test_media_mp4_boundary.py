import struct
import random
import threading
import tracemalloc
import unittest
from unittest.mock import patch

from drive_downloader.media_mp4_boundary import transform_boundary
from drive_downloader.media_merge import MediaMergeError
from drive_downloader.media_process import WorkerError
from tests.test_media_mp4_tables import table


def expand(payload):
    result=[]
    for count,value in struct.iter_unpack('>Ii' if payload[0] else '>II',payload[8:]):
        result.extend([value]*count)
    return result


class BoundaryTableTests(unittest.TestCase):
    def test_reordered_vfr_uses_display_successor_not_decode_delta(self):
        # PTS in decode order: 0, 30, 10, 20. The sample at 10 has
        # decode delta 20 but ends visually at 20, before requested start 25.
        result=transform_boundary(table([(1,10),(1,10),(1,20),(1,10)]),
            table([(1,0),(1,20),(1,-10),(1,-20)],1,True),25,35,presentation_end=40)
        deltas=expand(result.stts);offsets=expand(result.ctts)
        dts=0;pts=[]
        for delta,offset in zip(deltas,offsets):pts.append(dts+offset);dts+=delta
        self.assertEqual(pts,[0,30,10,25])
        self.assertEqual(deltas,[10,5,20,5])
        self.assertEqual(result.intersecting_samples,2)
        with self.assertRaisesRegex(MediaMergeError,'presentation_end_required'):
            transform_boundary(table([(1,10),(1,10),(1,20),(1,10)]),
                table([(1,0),(1,20),(1,-10),(1,-20)],1,True),25,35)

    def test_presentation_edges_against_sorted_interval_oracle(self):
        rng=random.Random(721)
        for _ in range(80):
            display_deltas=[rng.randrange(5,21) for _ in range(16)]
            starts=[0]
            for delta in display_deltas:starts.append(starts[-1]+delta)
            order=list(range(16));rng.shuffle(order)
            decode_deltas=[rng.randrange(5,21) for _ in range(16)]
            dts=0;offsets=[]
            for index,delta in zip(order,decode_deltas):
                offsets.append(starts[index]-dts);dts+=delta
            first=rng.randrange(starts[-1]-1);last=rng.randrange(first+1,starts[-1]+1)
            result=transform_boundary(table([(1,x) for x in decode_deltas]),
                table([(1,x) for x in offsets],1,True),first,last,presentation_end=starts[-1])
            dts=0;visible=[]
            for index,delta,offset in zip(order,expand(result.stts),expand(result.ctts)):
                pts=dts+offset;dts+=delta
                expected_visible=starts[index]<last and starts[index+1]>first
                self.assertEqual(first<=pts<last,expected_visible)
                if expected_visible:
                    visible.append(index)
                    self.assertEqual(pts,max(first,starts[index]))
                    self.assertEqual(delta,min(last,starts[index+1])-max(first,starts[index]))
            self.assertEqual(sorted(visible),[i for i in range(16) if starts[i]<last and starts[i+1]>first])

    def test_ambiguous_edges_and_invalid_terminal_extent(self):
        with self.assertRaisesRegex(MediaMergeError,'presentation_ambiguous'):
            transform_boundary(table([(2,100)]),table([(1,0),(1,-100)],1,True),10,20)
        for end in (True,0,1<<65,200):
            with self.subTest(end=end),self.assertRaises(MediaMergeError):
                transform_boundary(table([(3,100)]),None,10,20,presentation_end=end)

    def test_display_edge_can_require_longer_decode_delta(self):
        result=transform_boundary(table([(3,5)]),table([(1,0),(1,25),(1,10)]),
                                  1,25,presentation_end=40)
        self.assertEqual(expand(result.stts),[19,5,5])
        self.assertEqual(result.lengthened_samples,1)
        self.assertEqual(result.shortened_samples,0)

    def test_reorder_limits_bound_sorting_and_decode_backlog(self):
        with self.assertRaisesRegex(MediaMergeError,'presentation_reorder_limit'):
            transform_boundary(table([(4,100)]),table([(2,200),(2,-200)],1,True),
                               0,400,max_reorder_samples=1)
        # The first decoded sample is presented last. Sorting succeeds but
        # restoring decode order would require an excessive retained backlog.
        with self.assertRaisesRegex(MediaMergeError,'presentation_reorder_limit'):
            transform_boundary(table([(10,10)]),table([(1,90),(9,-10)],1,True),
                               0,100,max_reorder_samples=2)
        for limit in (True,0,16385):
            with self.subTest(limit=limit),self.assertRaises(MediaMergeError):
                transform_boundary(table([(2,10)]),None,0,10,max_reorder_samples=limit)

    def test_bframe_order_and_partial_edges(self):
        result=transform_boundary(table([(4,100)]),table([(1,0),(1,200),(2,-100)],1,True),150,250)
        self.assertEqual(expand(result.stts),[100,100,50,50])
        self.assertEqual(expand(result.ctts),[0,49,-50,-50])
        self.assertEqual((result.samples,result.intersecting_samples,result.shortened_samples,result.hidden_after_samples),(4,2,2,1))
        self.assertEqual(result.media_duration,300)
        # Reconstruct PTS to verify presentation, independently of run encoding.
        dts=0;pts=[]
        for delta,offset in zip(expand(result.stts),expand(result.ctts)):
            pts.append(dts+offset);dts+=delta
        self.assertEqual(pts,[0,149,150,200])

    def test_window_inside_one_sample(self):
        result=transform_boundary(table([(3,100)]),None,120,140)
        self.assertEqual(expand(result.stts),[100,20,100])
        self.assertEqual(expand(result.ctts),[0,20,-1])
        self.assertEqual(result.shortened_samples,1)
        self.assertEqual(result.intersecting_samples,1)

    def test_zero_start_hidden_samples_get_negative_pts(self):
        result=transform_boundary(table([(3,100)]),None,0,50)
        self.assertEqual(result.ctts[0],1)
        self.assertEqual(expand(result.ctts),[0,-51,-151])
        self.assertEqual(result.media_duration,250)

    def test_run_compression_does_not_expand_sample_arrays(self):
        tracemalloc.start()
        try:
            result=transform_boundary(table([(100000,1)]),None,0,100000)
            peak=tracemalloc.get_traced_memory()[1]
        finally:tracemalloc.stop()
        self.assertEqual(result.samples,100000)
        self.assertEqual(len(result.stts),16);self.assertEqual(len(result.ctts),16)
        self.assertLess(peak,1024*1024)

    def test_large_reordered_stream_uses_bounded_lookahead(self):
        tracemalloc.start()
        try:
            result=transform_boundary(table([(100000,1)]),
                table([(1,1),(1,-1),(99998,0)],1,True),0,100000)
            peak=tracemalloc.get_traced_memory()[1]
        finally:tracemalloc.stop()
        self.assertEqual(result.samples,100000)
        self.assertEqual(len(result.stts),16)
        self.assertEqual(len(result.ctts),32)
        self.assertLess(peak,1024*1024)

    def test_sample_count_mismatch_and_invalid_runs(self):
        for timing,composition in ((table([(3,100)]),table([(2,0)])),
                                   (table([(2,100)]),table([(3,0)])),
                                   (table([(0,100)]),None),
                                   (table([(1,0)]),None),
                                   (table([]),None),
                                   (table([(1,100)])[:-1],None)):
            with self.subTest(timing=timing),self.assertRaises(MediaMergeError):
                transform_boundary(timing,composition,0,50)

    def test_limits_and_no_visible_samples(self):
        with self.assertRaisesRegex(MediaMergeError,'sample_limit'):
            transform_boundary(table([(3,100)]),None,0,250,max_samples=2)
        with self.assertRaisesRegex(MediaMergeError,'metadata_limit'):
            transform_boundary(table([(3,100)]),None,0,50,max_output_bytes=32)
        with self.assertRaisesRegex(MediaMergeError,'without_samples'):
            transform_boundary(table([(3,100)]),None,400,450)
        with self.assertRaisesRegex(MediaMergeError,'timing_overflow'):
            transform_boundary(table([(3,1<<31)]),None,0,1)

    def test_cancellation_during_processing_and_deadline(self):
        class Cancel:
            calls=0
            def is_set(self):
                self.calls+=1
                return self.calls>=4
        with self.assertRaisesRegex(WorkerError,'cancelled'):
            transform_boundary(table([(10000,1)]),None,0,10000,cancel_event=Cancel())
        with patch('drive_downloader.media_mp4_boundary.time.monotonic',side_effect=[0,2]):
            with self.assertRaisesRegex(WorkerError,'timeout'):
                transform_boundary(table([(1,100)]),None,0,50,timeout=1)
        cancel=threading.Event();cancel.set()
        with self.assertRaisesRegex(WorkerError,'cancelled'):
            transform_boundary(table([(1,100)]),None,0,50,cancel_event=cancel)

    def test_invalid_parameters(self):
        for kw in ({'first':True,'last':2},{'first':0,'last':0},{'first':0,'last':2,'timeout':10**400},
                   {'first':0,'last':2,'max_samples':True},{'first':0,'last':2,'max_output_bytes':1}):
            with self.subTest(kw=kw),self.assertRaises(MediaMergeError):
                transform_boundary(table([(1,100)]),None,**kw)
