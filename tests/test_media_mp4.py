from fractions import Fraction
import os
from pathlib import Path
import shutil
import struct
import subprocess
import tempfile
import threading
import unittest
from unittest.mock import patch

from drive_downloader.media_mp4 import inspect_movie
from drive_downloader.media_merge import MediaMergeError
from drive_downloader.media_process import WorkerError


def box(kind,payload,extended=False):
    return (struct.pack('>I4sQ',1,kind,len(payload)+16) if extended else
            struct.pack('>I4s',len(payload)+8,kind))+payload


def header(kind,scale,duration,version):
    payload=bytes([version])+b'\0'*3+b'\0'*(16 if version else 8)
    payload+=struct.pack('>IQ' if version else '>II',scale,duration)
    return box(kind,payload)


def track(identifier=1,version=0,edits=True):
    tkhd=bytes([version])+b'\0'*3+b'\0'*(16 if version else 8)
    tkhd+=struct.pack('>II',identifier,0)+duration_bytes(2000,version)
    edit=b''
    if edits:
        # An empty edit followed by a normal-rate interval with preroll offset.
        elst=bytes([version])+b'\0'*3+struct.pack('>I',2)
        for duration,media_time in ((250,-1),(1750,1024)):
            elst+=struct.pack('>Qqi' if version else '>Iii',duration,media_time,65536)
        edit=box(b'edts',box(b'elst',elst))
    return box(b'trak',box(b'tkhd',tkhd)+edit+box(b'mdia',header(b'mdhd',48000,96000,version)))


def duration_bytes(value,version):return struct.pack('>Q' if version else '>I',value)


def movie(version=0,tracks=None,extra=b''):
    return box(b'ftyp',b'isom\0\0\0\0isom')+box(b'moov',header(b'mvhd',1000,2000,version)+
        (track(version=version) if tracks is None else tracks)+extra)+box(b'mdat',b'opaque media')


class MP4TimingTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory();self.addCleanup(self.temp.cleanup)
        self.root=Path(self.temp.name);self.path=self.root/'input'

    def inspect(self,data,**kw):
        self.path.write_bytes(data);fd=os.open(self.path,os.O_RDONLY)
        try:return inspect_movie(fd,**kw)
        finally:os.close(fd)

    def test_both_versions_preserve_exact_fields_and_empty_edit(self):
        for version in (0,1):
            with self.subTest(version=version):
                data=movie(version);result=self.inspect(data);t=result.tracks[0]
                self.assertEqual(result.timescale.value,1000)
                self.assertEqual(result.duration.value,2000)
                self.assertEqual(result.duration.width,8 if version else 4)
                self.assertEqual(t.timescale.value,48000)
                self.assertEqual([e.media_time.value for e in t.edits],[-1,1024])
                self.assertEqual(t.edits[1].rate,Fraction(1))
                field=t.edits[1].media_time
                self.assertEqual(int.from_bytes(data[field.offset:field.offset+field.width],'big'),1024)
                self.assertFalse(result.fragmented)

    def test_extended_uuid_and_eof_boxes_are_skipped(self):
        data=box(b'uuid',b'1'*16+b'opaque',extended=True)+movie()+struct.pack('>I4s',0,b'free')+b'tail'
        self.assertEqual(len(self.inspect(data).tracks),1)

    def test_sparse_large_media_is_not_read_and_fd_position_is_preserved(self):
        prefix=movie()[:-20]  # Remove the fixture mdat header and 12-byte body.
        # Build a sparse 3 GiB mdat after the small metadata.
        with self.path.open('wb') as out:
            out.write(prefix);out.write(struct.pack('>I4sQ',1,b'mdat',3*1024**3))
            out.truncate(len(prefix)+3*1024**3)
        fd=os.open(self.path,os.O_RDONLY)
        try:
            os.lseek(fd,7,os.SEEK_SET);result=inspect_movie(fd)
            self.assertLess(result.bytes_read,1024)
            self.assertEqual(result.media_boxes[0].end-result.media_boxes[0].start,3*1024**3)
            self.assertEqual(os.lseek(fd,0,os.SEEK_CUR),7)
        finally:os.close(fd)

    def test_duplicate_movie_track_ids_and_required_boxes_rejected(self):
        for data in (movie(tracks=track()+track()),movie()+box(b'moov',b''),movie(tracks=b'')):
            with self.subTest(data=data[:20]),self.assertRaises(MediaMergeError):self.inspect(data)

    def test_bad_sizes_and_versions_rejected(self):
        for data in (b'1234567',struct.pack('>I4s',4,b'free'),struct.pack('>I4s',100,b'free'),
                     struct.pack('>I4s',1,b'free'),struct.pack('>I4sQ',1,b'uuid',20)+b'1234',
                     movie(version=2),movie(extra=struct.pack('>I4s',0,b'free'))):
            with self.subTest(data=data[:20]),self.assertRaises(MediaMergeError):self.inspect(data)

    def test_fragmented_movie_is_explicit_and_absent_edit_is_preserved(self):
        result=self.inspect(movie(tracks=track(edits=False),extra=box(b'mvex',b'')))
        self.assertTrue(result.fragmented);self.assertEqual(result.tracks[0].edits,())

    def test_invalid_scale_and_edit_length(self):
        data=movie();scale=data.index(b'mvhd')+4+12
        invalid=data[:scale]+b'\0'*4+data[scale+4:]
        with self.assertRaises(MediaMergeError):self.inspect(invalid)
        count=data.index(b'elst')+4+4
        invalid=data[:count]+struct.pack('>I',3)+data[count+4:]
        with self.assertRaises(MediaMergeError):self.inspect(invalid)

    def test_cancel_timeout_and_changed_input(self):
        cancel=threading.Event();cancel.set()
        with self.assertRaisesRegex(WorkerError,'cancelled'):self.inspect(movie(),cancel_event=cancel)
        with self.assertRaisesRegex(WorkerError,'timeout'):
            with patch('drive_downloader.media_mp4.time.monotonic',side_effect=[0,2]):
                self.inspect(movie(),timeout=1)
        original=os.pread;changed=False
        def mutate(fd,size,offset):
            nonlocal changed
            data=original(fd,size,offset)
            if not changed:
                with self.path.open('ab') as out:out.write(b'x')
                changed=True
            return data
        with patch('drive_downloader.media_mp4.os.pread',side_effect=mutate):
            with self.assertRaisesRegex(MediaMergeError,'input_changed'):self.inspect(movie())

    def test_metadata_cardinality_limits(self):
        with self.assertRaisesRegex(MediaMergeError,'box_limit'):
            self.inspect(box(b'free',b'')*100001)
        with self.assertRaisesRegex(MediaMergeError,'track_limit'):
            self.inspect(movie(tracks=b''.join(track(i) for i in range(1,18))))
        data=movie();count=data.index(b'elst')+8
        data=data[:count]+struct.pack('>I',10001)+data[count+4:]
        with self.assertRaisesRegex(MediaMergeError,'edit_limit'):self.inspect(data)

    def test_invalid_arguments(self):
        for timeout in (False,0,float('inf'),10**400):
            with self.subTest(timeout=timeout),self.assertRaises(MediaMergeError):self.inspect(movie(),timeout=timeout)

    @unittest.skipUnless(shutil.which('ffmpeg'),'Local FFmpeg absent')
    def test_real_ffmpeg_edit_timings(self):
        target=self.root/'real.mp4'
        subprocess.run(['ffmpeg','-v','error','-f','lavfi','-i','color=size=32x24:rate=30:duration=1',
            '-c:v','libx264','-bf','3',str(target)],check=True,capture_output=True,timeout=20)
        result=self.inspect(target.read_bytes())
        self.assertEqual(Fraction(result.duration.value,result.timescale.value),1)
        t=result.tracks[0];self.assertEqual(len(t.edits),1)
        self.assertEqual(Fraction(t.edits[0].duration.value,result.timescale.value),1)
        self.assertEqual(Fraction(t.edits[0].media_time.value,t.timescale.value),Fraction(1,15))
        self.assertLess(result.bytes_read,1024)
