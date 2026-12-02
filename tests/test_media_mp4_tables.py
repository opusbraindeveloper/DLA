from fractions import Fraction
import struct
import os
import tempfile
import unittest

from drive_downloader.media_merge import MediaMergeError
from drive_downloader.media_mp4_tables import rescale_sample_table,rescale_composition_shift,rewrite_timing_header
from drive_downloader.media_mp4_tables import serialize_edit_list,rewrite_edit_list
from drive_downloader.media_mp4_plan import PlannedEdit
from drive_downloader.media_mp4 import _Reader
from tests.test_media_mp4 import box


def table(entries,version=0,signed=False):
    return bytes([version])+b'\0'*3+struct.pack('>I',len(entries))+b''.join(
        struct.pack('>Ii' if signed else '>II',count,value) for count,value in entries)


def header(kind,version=0):
    width=8 if version else 4
    middle=struct.pack('>II',7,0) if kind==b'tkhd' else struct.pack('>I',15360)
    tail_size={b'mvhd':80,b'mdhd':4,b'tkhd':60}[kind]
    flags=b'\0\0\7' if kind==b'tkhd' else b'\0'*3
    return bytes([version])+flags+(123).to_bytes(width,'big')+(456).to_bytes(width,'big')+middle+(3000).to_bytes(width,'big')+bytes(range(tail_size))


class MP4TableTests(unittest.TestCase):
    def test_edit_list_promotes_signed_media_time_and_unsigned_duration(self):
        for duration,media_time,version in (((1<<32)-1,(1<<31)-1,0),
                                          (1<<32,0,1),(1,1<<31,1)):
            with self.subTest(duration=duration,media_time=media_time):
                encoded=serialize_edit_list((PlannedEdit(duration,media_time,Fraction(1)),))
                self.assertEqual(encoded[0],version)
                self.assertEqual(struct.unpack_from('>Qqi' if version else '>Iii',encoded,8),
                                 (duration,media_time,65536))

    def test_edit_list_empty_dwell_fractional_and_signed_rates_roundtrip(self):
        edits=(PlannedEdit(250,-1,Fraction(1)),PlannedEdit(50,1024,Fraction(0)),
               PlannedEdit(1750,2048,Fraction(3,2)),PlannedEdit(10,3000,Fraction(-1,2)))
        for minimum in (0,1):
            encoded=serialize_edit_list(edits,minimum_version=minimum)
            with tempfile.TemporaryDirectory() as temporary:
                path=os.path.join(temporary,'edits')
                with open(path,'wb') as stream:stream.write(box(b'edts',box(b'elst',encoded)))
                fd=os.open(path,os.O_RDONLY)
                try:
                    reader=_Reader(fd,30,None)
                    root=tuple(reader.boxes(0,reader.size,top=True))[0]
                    decoded=reader.edits(root)
                    self.assertEqual([(x.duration.value,x.media_time.value,x.rate) for x in decoded],
                                     [(x.duration,x.media_time,x.rate) for x in edits])
                finally:os.close(fd)

    def test_rewrite_edit_list_preserves_v1_and_can_replace_entry_count(self):
        old=serialize_edit_list((PlannedEdit(10,1<<31,Fraction(1)),))
        edits=(PlannedEdit(20,-1,Fraction(1)),PlannedEdit(50,10,Fraction(1)))
        new=rewrite_edit_list(old,edits)
        self.assertEqual(new[0],1);self.assertEqual(len(new),48)
        self.assertEqual(struct.unpack_from('>I',new,4)[0],2)
        self.assertEqual(rewrite_edit_list(old,()),b'\1'+b'\0'*7)
        self.assertEqual(serialize_edit_list(()),b'\0'*8)
        v0=serialize_edit_list(edits)
        self.assertEqual(rewrite_edit_list(v0,edits,minimum_version=1),new)
        with self.assertRaises(MediaMergeError):rewrite_edit_list(v0,edits,minimum_version=True)

    def test_edit_list_invalid_values_are_not_rounded_or_truncated(self):
        for edit in (PlannedEdit(True,0,Fraction(1)),PlannedEdit(1,True,Fraction(1)),
                     PlannedEdit(-1,0,Fraction(1)),PlannedEdit(1,-2,Fraction(1)),
                     PlannedEdit(1,1<<63,Fraction(1)),PlannedEdit(1<<64,0,Fraction(1)),
                     PlannedEdit(1,0,Fraction(1,3)),PlannedEdit(1,0,Fraction(1<<15)),
                     PlannedEdit(1,0,1.0)):
            with self.subTest(edit=edit),self.assertRaises(MediaMergeError):serialize_edit_list((edit,))
        with self.assertRaisesRegex(MediaMergeError,'overflow'):
            serialize_edit_list((PlannedEdit((1<<64)-2,0,Fraction(1)),PlannedEdit(1,0,Fraction(1))))
        with self.assertRaises(MediaMergeError):serialize_edit_list((),minimum_version=True)
        with self.assertRaises(MediaMergeError):serialize_edit_list((PlannedEdit(0,0,Fraction(1)),)*10001)

    def test_rewrite_edit_list_rejects_malformed_originals(self):
        original=serialize_edit_list((PlannedEdit(10,0,Fraction(1)),))
        for payload in (original[:-1],original+b'\0',b'\2'+original[1:],
                        original[:3]+b'\1'+original[4:],b'\0'*4+struct.pack('>I',2)+original[8:],
                        b'\0'*4+struct.pack('>I',1)+struct.pack('>Iii',10,-2,65536)):
            with self.subTest(payload=payload),self.assertRaises(MediaMergeError):rewrite_edit_list(payload,())

    def test_stts_rational_times_and_counts_preserved(self):
        data=table([(30,512),(1,256)])
        result=rescale_sample_table(b'stts',data,5)
        self.assertEqual(struct.unpack_from('>4I',result,8),(30,2560,1,1280))
        for old,new in ((512,2560),(256,1280)):
            self.assertEqual(Fraction(old,15360),Fraction(new,76800))
        self.assertEqual(rescale_sample_table(b'stts',data,1),data)

    def test_signed_bframe_offsets_remain_signed(self):
        data=table([(1,1024),(2,-512),(3,0)],1,True)
        result=rescale_sample_table(b'ctts',data,5)
        self.assertEqual(struct.unpack_from('>IiIiIi',result,8),(1,5120,2,-2560,3,0))
        unsigned=table([(1,3000000000)])
        self.assertEqual(rescale_sample_table(b'ctts',unsigned,1),unsigned)

    def test_table_overflow_malformed_payload_and_factor(self):
        for kind,data,factor in ((b'stts',table([(1,1<<31)]),2),
                                 (b'ctts',table([(1,-(1<<30))],1,True),3),
                                 (b'stts',table([(0,512)]),1),
                                 (b'stts',table([(1,512)])[:-1],1),
                                 (b'stts',table([(1,512)],1),1),
                                 (b'stts',table([(1,512)]),True)):
            with self.subTest(kind=kind,factor=factor),self.assertRaises(MediaMergeError):
                rescale_sample_table(kind,data,factor)

    def test_composition_shift_promotes_all_fields(self):
        data=b'\0'*4+struct.pack('>5i',0,-100,100,0,1<<30)
        result=rescale_composition_shift(data,4)
        self.assertEqual(result[0],1)
        self.assertEqual(struct.unpack_from('>5q',result,4),(0,-400,400,0,1<<32))
        with self.assertRaisesRegex(MediaMergeError,'overflow'):
            rescale_composition_shift(bytes([1])+b'\0'*3+struct.pack('>5q',0,0,0,0,1<<62),4)

    def test_headers_promote_without_changing_dates_flags_or_tail(self):
        for kind in (b'mvhd',b'mdhd',b'tkhd'):
            for version in (0,1):
                with self.subTest(kind=kind,version=version):
                    source=header(kind,version)
                    result=rewrite_timing_header(kind,source,duration=1<<32,
                        **({} if kind==b'tkhd' else {'timescale':76800}))
                    self.assertEqual(result[0],1);self.assertEqual(result[1:4],source[1:4])
                    self.assertEqual(struct.unpack_from('>QQ',result,4),(123,456))
                    offset=28 if kind==b'tkhd' else 24
                    self.assertEqual(struct.unpack_from('>Q',result,offset)[0],1<<32)
                    tail={b'mvhd':80,b'mdhd':4,b'tkhd':60}[kind]
                    self.assertEqual(result[-tail:],source[-tail:])
                    if kind==b'tkhd':self.assertEqual(result[20:28],struct.pack('>II',7,0))
                    else:self.assertEqual(struct.unpack_from('>I',result,20)[0],76800)

    def test_small_duration_preserves_v0_and_sentinel_promotes(self):
        for duration,version in ((3000,0),((1<<32)-1,1)):
            self.assertEqual(rewrite_timing_header(b'mdhd',header(b'mdhd'),duration=duration,timescale=15360)[0],version)
        with self.assertRaises(MediaMergeError):
            rewrite_timing_header(b'mdhd',header(b'mdhd'),duration=(1<<64)-1,timescale=15360)

    def test_header_boundaries(self):
        for data,scale in ((header(b'mdhd')[:-1],1),(header(b'mdhd'),0),(header(b'mdhd'),1<<32)):
            with self.assertRaises(MediaMergeError):rewrite_timing_header(b'mdhd',data,duration=1,timescale=scale)
