import os
from pathlib import Path
import random
import shutil
import struct
import subprocess
import tempfile
import threading
import tracemalloc
import unittest
from unittest.mock import patch

from drive_downloader.media_mp4 import _Reader
from drive_downloader.media_mp4_layout import KINDS,validate_sample_layout,validate_disjoint_layouts
from drive_downloader.media_merge import MediaMergeError
from drive_downloader.media_process import WorkerError


def entries(fmt,rows,version=0):
    return bytes([version])+b'\0'*3+struct.pack('>I',len(rows))+b''.join(struct.pack('>'+fmt,*row) for row in rows)


def sizes(values):return b'\0'*8+struct.pack('>I',len(values))+struct.pack('>'+str(len(values))+'I',*values)


def tables():
    return {b'stts':entries('II',[(4,100)]),b'ctts':entries('Ii',[(2,100),(2,-100)],1),
        b'stsc':entries('III',[(1,2,1)]),b'stsz':sizes([3,4,2,5]),
        b'stco':entries('I',[(100,),(120,)]),b'stss':entries('I',[(1,),(3,)])}


class SampleLayoutTests(unittest.TestCase):
    def validate(self,data=None,**kw):
        return validate_sample_layout(tables() if data is None else data,((100,200),),description_count=2,**kw)

    def test_consistent_counts_timing_sizes_and_extents(self):
        result=self.validate(expected_duration=400)
        self.assertEqual((result.samples,result.chunks,result.media_bytes,result.decode_duration),(4,2,14,400))
        self.assertEqual(result.sync_samples,2)
        self.assertEqual(result.descriptions_used,(1,))
        self.assertEqual(list(struct.iter_unpack('>QQ',result.packed_ranges)),[(100,107),(120,127)])
        self.assertEqual(result.overlapping_chunks,0)

    def test_compact_sizes_all_widths_and_odd_nibble_count(self):
        for bits in (4,8,16):
            data=tables();data.pop(b'stsz');values=[3,4,2,5]
            body=bytes([0x34,0x25]) if bits==4 else bytes(values) if bits==8 else struct.pack('>4H',*values)
            data[b'stz2']=b'\0'*7+bytes([bits])+struct.pack('>I',4)+body
            with self.subTest(bits=bits):self.assertEqual(self.validate(data).media_bytes,14)
        data={b'stts':entries('II',[(3,1)]),b'stsc':entries('III',[(1,3,1)]),
              b'stco':entries('I',[(100,)]),b'stz2':b'\0'*7+b'\4'+struct.pack('>I',3)+b'\x34\x2f'}
        self.assertEqual(self.validate(data).media_bytes,9)  # Unused low nibble is ignored.

    def test_uniform_size_and_zero_byte_samples(self):
        data=tables();data[b'stsz']=b'\0'*4+struct.pack('>II',2,4)
        self.assertEqual(self.validate(data).media_bytes,8)
        data[b'stsz']=sizes([0,0,0,0]);data[b'stco']=entries('I',[(200,),(200,)])
        result=self.validate(data)
        self.assertEqual(result.media_bytes,0);self.assertEqual(result.packed_ranges,b'')

    def test_consistent_empty_track_is_not_silently_discarded(self):
        data={b'stts':entries('II',[]),b'stsc':entries('III',[]),
              b'stco':entries('I',[]),b'stsz':sizes([])}
        for descriptions in (0,1):
            result=validate_sample_layout(data,(),description_count=descriptions,expected_duration=0)
            self.assertEqual((result.samples,result.chunks,result.media_bytes,result.decode_duration),(0,0,0,0))
            self.assertEqual(result.packed_ranges,b'')
        with self.assertRaisesRegex(MediaMergeError,'sample_chunk_mismatch'):
            validate_sample_layout(tables(),((100,200),),description_count=0)

    def test_co64_above_4gib_and_multiple_media_ranges(self):
        data=tables();data.pop(b'stco');data[b'co64']=entries('Q',[(1<<33,),(1<<34,)])
        result=validate_sample_layout(data,((1<<33,(1<<33)+7),(1<<34,(1<<34)+7)),description_count=1)
        self.assertEqual(result.media_bytes,14)

    def test_description_switches_and_unordered_chunks(self):
        data=tables();data[b'stsc']=entries('III',[(1,1,2),(3,2,1)])
        data[b'stco']=entries('I',[(140,),(100,),(120,)])
        result=self.validate(data)
        self.assertEqual(result.descriptions_used,(1,2))
        self.assertEqual(list(struct.iter_unpack('>QQ',result.packed_ranges)),[(100,104),(120,127),(140,143)])

    def test_arbitrary_chunk_order_matches_sorted_oracle(self):
        rng=random.Random(81)
        for _ in range(20):
            offsets=list(range(100,200,2));rng.shuffle(offsets)
            data={b'stts':entries('II',[(50,1)]),b'stsc':entries('III',[(1,1,1)]),
                  b'stco':entries('I',[(x,) for x in offsets]),b'stsz':b'\0'*4+struct.pack('>II',1,50)}
            result=self.validate(data)
            self.assertEqual(list(struct.iter_unpack('>QQ',result.packed_ranges)),[(x,x+1) for x in sorted(offsets)])

    def test_shared_bytes_are_reported_and_disjoint_policy_is_explicit(self):
        data=tables();data[b'stco']=entries('I',[(100,),(103,)])
        result=self.validate(data);self.assertEqual(result.overlapping_chunks,1)
        with self.assertRaisesRegex(MediaMergeError,'sample_tracks_overlap'):validate_disjoint_layouts((result,))
        first=self.validate();data[b'stco']=entries('I',[(140,),(160,)])
        validate_disjoint_layouts((first,self.validate(data)))
        with self.assertRaisesRegex(MediaMergeError,'sample_tracks_overlap'):validate_disjoint_layouts((first,first))

    def test_invalid_offsets_and_crossing_payload_boundary(self):
        for offsets in ([(99,),(120,)],[(198,),(120,)],[(201,),(120,)]):
            data=tables();data[b'stco']=entries('I',offsets)
            with self.subTest(offsets=offsets),self.assertRaisesRegex(MediaMergeError,'sample_extent_invalid'):
                self.validate(data)

    def test_count_mismatch_timing_mapping_and_description(self):
        invalid=[(b'stts',entries('II',[(3,100)])),(b'ctts',entries('II',[(5,0)])),
                 (b'stsc',entries('III',[(2,2,1)])),(b'stsc',entries('III',[(1,3,1)])),
                 (b'stsc',entries('III',[(1,2,3)])),(b'stsc',entries('III',[(1,2,1),(1,2,1)])),
                 (b'stts',entries('II',[(4,0)])),(b'stsz',sizes([3,4,2]))]
        for kind,payload in invalid:
            data=tables();data[kind]=payload
            with self.subTest(kind=kind,payload=payload),self.assertRaises(MediaMergeError):self.validate(data)
        with self.assertRaisesRegex(MediaMergeError,'sample_timing_mismatch'):self.validate(expected_duration=399)

    def test_versions_lengths_flags_and_exclusive_tables(self):
        for kind in tables():
            for change in (lambda p:p[:-1],lambda p:bytes([2])+p[1:],lambda p:p[:3]+b'\1'+p[4:]):
                data=tables();data[kind]=change(data[kind])
                with self.subTest(kind=kind),self.assertRaises(MediaMergeError):self.validate(data)
        data=tables();data[b'co64']=entries('Q',[(100,),(120,)])
        with self.assertRaises(MediaMergeError):self.validate(data)
        for rows in ([(3,),(1,)],[(1,),(1,)],[(0,)],[(5,)]):
            data=tables();data[b'stss']=entries('I',rows)
            with self.subTest(rows=rows),self.assertRaisesRegex(MediaMergeError,'sync_sample_invalid'):self.validate(data)

    def test_cancellation_limits_and_extent_arguments(self):
        event=threading.Event();event.set()
        with self.assertRaisesRegex(WorkerError,'cancelled'):self.validate(cancel_event=event)
        with self.assertRaisesRegex(MediaMergeError,'sample_limit'):self.validate(max_samples=3)
        for ranges in ((),((100,90),),((100,200),(150,250)),((True,200),)):
            with self.subTest(ranges=ranges),self.assertRaises(MediaMergeError):
                validate_sample_layout(tables(),ranges,description_count=1)
        with self.assertRaisesRegex(WorkerError,'cancelled'):validate_disjoint_layouts((self.validate(),),cancel_event=event)

    def test_many_samples_do_not_allocate_sample_objects(self):
        data={b'stts':entries('II',[(100000,1)]),b'stsc':entries('III',[(1,100000,1)]),
              b'stco':entries('I',[(100,)]),b'stsz':b'\0'*4+struct.pack('>II',1,100000)}
        tracemalloc.start()
        try:
            result=validate_sample_layout(data,((100,100100),),description_count=1)
            peak=tracemalloc.get_traced_memory()[1]
        finally:tracemalloc.stop()
        self.assertEqual(result.samples,100000);self.assertLess(peak,1024*1024)

    def test_processing_deadline_cancel_and_metadata_budget(self):
        data={b'stts':entries('II',[(100000,1)]),b'stsc':entries('III',[(1,100000,1)]),
              b'stco':entries('I',[(100,)]),b'stsz':b'\0'*4+struct.pack('>II',1,100000)}
        class Cancel:
            calls=0
            def is_set(self):
                self.calls+=1
                return self.calls>=8
        with self.assertRaisesRegex(WorkerError,'cancelled'):
            validate_sample_layout(data,((100,100100),),description_count=1,cancel_event=Cancel())
        ticks=iter(i/4 for i in range(100))
        with patch('drive_downloader.media_mp4_layout.time.monotonic',side_effect=lambda:next(ticks)):
            with self.assertRaisesRegex(WorkerError,'timeout'):
                validate_sample_layout(data,((100,100100),),description_count=1,timeout=2)
        with self.assertRaisesRegex(MediaMergeError,'metadata_limit'):
            self.validate({b'stts':b'\0'*(8*1024*1024+1)})

    def test_reversed_chunks_use_packed_bounded_sorting(self):
        count=10000
        data={b'stts':entries('II',[(count,1)]),b'stsc':entries('III',[(1,1,1)]),
              b'stco':entries('I',[(x,) for x in range(100+count-1,99,-1)]),
              b'stsz':b'\0'*4+struct.pack('>II',1,count)}
        tracemalloc.start()
        try:
            result=validate_sample_layout(data,((100,100+count),),description_count=1)
            peak=tracemalloc.get_traced_memory()[1]
        finally:tracemalloc.stop()
        self.assertEqual(len(result.packed_ranges),count*16)
        self.assertEqual(struct.unpack_from('>QQ',result.packed_ranges),(100,101))
        self.assertEqual(result.overlapping_chunks,0)
        self.assertLess(peak,2*1024*1024)

    @unittest.skipUnless(shutil.which('ffmpeg'),'FFmpeg required for owned real layout fixture')
    def test_real_h264_aac_layout_without_reading_media(self):
        with tempfile.TemporaryDirectory() as temporary:
            path=Path(temporary)/'fixture.mp4'
            subprocess.run(['ffmpeg','-v','error','-f','lavfi','-i','testsrc2=size=160x90:rate=30:duration=1',
                '-f','lavfi','-i','sine=sample_rate=48000:duration=1','-c:v','libx264','-bf','3',
                '-c:a','aac','-shortest',str(path)],check=True,capture_output=True,timeout=30)
            fd=os.open(path,os.O_RDONLY)
            try:
                os.lseek(fd,7,os.SEEK_SET);reader=_Reader(fd,30,None)
                top=tuple(reader.boxes(0,reader.size,top=True));media=tuple((x.payload,x.end) for x in top if x.kind==b'mdat')
                layouts=[]
                for track in reader.children(reader.one(top,b'moov')):
                    if track.kind!=b'trak':continue
                    mdia=reader.children(reader.one(reader.children(track),b'mdia'))
                    _,duration=reader.timing(reader.one(mdia,b'mdhd'))
                    minf=reader.children(reader.one(mdia,b'minf'))
                    stbl=reader.children(reader.one(minf,b'stbl'))
                    descriptions=reader.field(reader.one(stbl,b'stsd'),4,4).value
                    payloads={entry.kind:reader.read(entry.payload,entry.end-entry.payload) for entry in stbl if entry.kind in KINDS}
                    layouts.append(validate_sample_layout(payloads,media,description_count=descriptions,expected_duration=duration.value))
                self.assertEqual(len(layouts),2);validate_disjoint_layouts(tuple(layouts))
                self.assertEqual(layouts[0].samples,30)
                self.assertGreater(layouts[1].samples,40)
                self.assertLess(reader.bytes_read,reader.size//2)
                self.assertEqual(os.lseek(fd,0,os.SEEK_CUR),7)
                reader.unchanged()
            finally:os.close(fd)


if __name__=='__main__':unittest.main()
