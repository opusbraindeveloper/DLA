import hashlib
import os
from pathlib import Path
import struct
import tempfile
import threading
import tracemalloc
import unittest
from unittest.mock import patch

from drive_downloader.media_mp4_relocate import inspect_relocation_source,relocate_movie,CHUNK_BYTES
from drive_downloader.media_merge import MediaMergeError
from drive_downloader.media_process import WorkerError
from tests.test_media_mp4 import box,movie


class RelocationTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory();self.addCleanup(self.temp.cleanup)
        self.root=Path(self.temp.name);self.source=self.root/'source';self.output=self.root/'output'
        self.source.write_bytes(movie())
        self.input_fd=os.open(self.source,os.O_RDONLY)
        self.output_fd=os.open(self.output,os.O_CREAT|os.O_EXCL|os.O_RDWR,0o600)
        self.addCleanup(os.close,self.input_fd);self.addCleanup(os.close,self.output_fd)
        self.replacement=box(b'moov',box(b'free',b'rebuilt metadata'))

    def write(self,**kwargs):
        return relocate_movie(self.input_fd,self.output_fd,inspect_relocation_source(self.input_fd),
            self.replacement,max_output_bytes=100*1024*1024,**kwargs)

    def test_preserves_media_offsets_positions_and_verified_receipts(self):
        before=self.source.read_bytes();source=inspect_relocation_source(self.input_fd)
        os.lseek(self.input_fd,7,os.SEEK_SET);os.lseek(self.output_fd,9,os.SEEK_SET)
        result=self.write();after=self.output.read_bytes()
        expected=bytearray(before);expected[source.movie.start+4:source.movie.start+8]=b'free'
        self.assertEqual(after,bytes(expected)+self.replacement)
        self.assertEqual(self.source.read_bytes(),before)
        self.assertEqual(result['sha256'],hashlib.sha256(after).hexdigest())
        self.assertEqual(result['source_sha256'],hashlib.sha256(before).hexdigest())
        media=b''.join(before[entry.payload:entry.end] for entry in source.media)
        self.assertEqual(result['media_payloads_sha256'],hashlib.sha256(media).hexdigest())
        self.assertEqual(os.lseek(self.input_fd,0,os.SEEK_CUR),7)
        self.assertEqual(os.lseek(self.output_fd,0,os.SEEK_CUR),9)
        self.assertFalse(result['published'])
        self.assertEqual(result['validation'],'relocation_envelope_only')

    def test_extended_moov_and_multiple_media_boxes(self):
        self.source.write_bytes(box(b'ftyp',b'isom')+box(b'mdat',b'abc')+
            box(b'moov',b'original',extended=True)+box(b'mdat',b'defgh'))
        self.replacement=box(b'moov',b'new',extended=True)
        result=self.write()
        self.assertEqual(result['media_payloads_sha256'],hashlib.sha256(b'abcdefgh').hexdigest())

    def test_copy_patch_crosses_chunk_boundary(self):
        # moov's four-byte type straddles two source-copy chunks.
        prefix=box(b'free',b'x'*(CHUNK_BYTES-14))
        self.source.write_bytes(prefix+box(b'moov',b'metadata')+box(b'mdat',b'payload'))
        source=inspect_relocation_source(self.input_fd)
        self.assertEqual(source.movie.start+4,CHUNK_BYTES-2)
        self.write();data=self.output.read_bytes()
        self.assertEqual(data[source.movie.start+4:source.movie.start+8],b'free')

    def test_short_writes_are_completed(self):
        original=os.pwrite
        with patch('drive_downloader.media_mp4_relocate.os.pwrite',side_effect=lambda fd,data,offset:original(fd,data[:7],offset)):
            result=self.write()
        self.assertEqual(result['bytes'],self.output.stat().st_size)

    def test_stale_prepared_source_is_rejected(self):
        source=inspect_relocation_source(self.input_fd)
        self.source.write_bytes(movie()+box(b'free',b'change'))
        with self.assertRaisesRegex(MediaMergeError,'input_changed'):
            relocate_movie(self.input_fd,self.output_fd,source,self.replacement,max_output_bytes=100000)
        self.assertEqual(self.output.stat().st_size,0)

    def test_output_limit_and_nonempty_target_do_not_mutate_files(self):
        source=inspect_relocation_source(self.input_fd)
        with self.assertRaisesRegex(MediaMergeError,'output_limit'):
            relocate_movie(self.input_fd,self.output_fd,source,self.replacement,max_output_bytes=1)
        os.pwrite(self.output_fd,b'preserve',0)
        with self.assertRaisesRegex(MediaMergeError,'descriptor_invalid'):self.write()
        self.assertEqual(self.output.read_bytes(),b'preserve')

    def test_unsafe_top_level_or_eof_extents_reject(self):
        for extra in (box(b'sidx',b''),box(b'uuid',b'x'*16),struct.pack('>I4s',0,b'free')):
            with self.subTest(extra=extra):
                self.source.write_bytes(movie()+extra)
                with self.assertRaisesRegex(MediaMergeError,'relocation_unsupported'):
                    inspect_relocation_source(self.input_fd)

    def test_bad_replacement_envelopes_reject(self):
        source=inspect_relocation_source(self.input_fd)
        for data in (b'',box(b'mdat',b'x'),box(b'moov',b'x')+b'extra',struct.pack('>I4s',0,b'moov')):
            with self.subTest(data=data),self.assertRaises(MediaMergeError):
                relocate_movie(self.input_fd,self.output_fd,source,data,max_output_bytes=100000)
        self.assertEqual(self.output.stat().st_size,0)

    def test_cancel_after_writing_clears_owned_output(self):
        cancel=threading.Event();original=os.pwrite
        def write(fd,data,offset):
            result=original(fd,data,offset);cancel.set();return result
        with patch('drive_downloader.media_mp4_relocate.os.pwrite',side_effect=write):
            with self.assertRaisesRegex(WorkerError,'cancelled'):self.write(cancel_event=cancel)
        self.assertEqual(self.output.stat().st_size,0)

    def test_timeout_after_write_clears_owned_output(self):
        now=[0];original=os.pwrite
        def write(fd,data,offset):
            result=original(fd,data,offset);now[0]=2;return result
        with patch('drive_downloader.media_mp4_relocate.time.monotonic',side_effect=lambda:now[0]), \
             patch('drive_downloader.media_mp4_relocate.os.pwrite',side_effect=write):
            with self.assertRaisesRegex(WorkerError,'timeout'):self.write(timeout=1)
        self.assertEqual(self.output.stat().st_size,0)

    def test_io_failure_after_partial_write_clears_owned_output(self):
        original=os.pwrite
        def write(fd,data,offset):
            original(fd,data[:10],offset)
            raise OSError('injected storage failure')
        with patch('drive_downloader.media_mp4_relocate.os.pwrite',side_effect=write):
            with self.assertRaisesRegex(OSError,'storage failure'):self.write()
        self.assertEqual(self.output.stat().st_size,0)

    def test_cleanup_storage_failure_is_reported(self):
        cancel=threading.Event();original=os.pwrite
        def write(fd,data,offset):
            result=original(fd,data,offset);cancel.set();return result
        with patch('drive_downloader.media_mp4_relocate.os.pwrite',side_effect=write), \
             patch('drive_downloader.media_mp4_relocate.os.ftruncate',side_effect=OSError('storage unavailable')):
            with self.assertRaisesRegex(MediaMergeError,'output_cleanup_failed'):
                self.write(cancel_event=cancel)
        self.assertGreater(self.output.stat().st_size,0)

    def test_replaced_output_descriptor_does_not_truncate_foreign_inode(self):
        foreign=self.root/'foreign';foreign.write_bytes(b'preserve unrelated bytes')
        other=os.open(foreign,os.O_RDWR);self.addCleanup(os.close,other)
        original=os.pwrite
        def write(fd,data,offset):
            result=original(fd,data,offset);os.dup2(other,fd);return result
        with patch('drive_downloader.media_mp4_relocate.os.pwrite',side_effect=write):
            with self.assertRaisesRegex(MediaMergeError,'output_changed'):self.write()
        self.assertEqual(foreign.read_bytes(),b'preserve unrelated bytes')
        self.assertGreater(self.output.stat().st_size,0)

    def test_source_mutation_during_copy_clears_output(self):
        original=os.pwrite
        def write(fd,data,offset):
            result=original(fd,data,offset)
            with self.source.open('ab') as changed:changed.write(b'changed')
            return result
        with patch('drive_downloader.media_mp4_relocate.os.pwrite',side_effect=write):
            with self.assertRaisesRegex(MediaMergeError,'input_changed'):self.write()
        self.assertEqual(self.output.stat().st_size,0)

    def test_readback_detects_corruption(self):
        original=os.fsync
        def sync(fd):
            if os.fstat(fd).st_size:os.pwrite(fd,b'X',0)
            return original(fd)
        with patch('drive_downloader.media_mp4_relocate.os.fsync',side_effect=sync):
            with self.assertRaisesRegex(MediaMergeError,'output_hash_mismatch'):self.write()
        self.assertEqual(self.output.stat().st_size,0)

    def test_linked_away_output_is_preserved_on_failure(self):
        original=os.pwrite
        def write(fd,data,offset):
            result=original(fd,data,offset);os.link(self.output,self.root/'linked');return result
        with patch('drive_downloader.media_mp4_relocate.os.pwrite',side_effect=write):
            with self.assertRaisesRegex(MediaMergeError,'output_changed'):self.write()
        self.assertGreater(self.output.stat().st_size,0)
        self.assertEqual(self.output.read_bytes(),(self.root/'linked').read_bytes())

    def test_large_media_is_streamed_in_bounded_memory(self):
        with self.source.open('wb') as stream:
            stream.write(box(b'moov',b'metadata'))
            stream.write(struct.pack('>I4s',24*1024*1024,b'mdat'))
            stream.truncate(stream.tell()+24*1024*1024-8)
        tracemalloc.start()
        try:
            result=self.write();peak=tracemalloc.get_traced_memory()[1]
        finally:tracemalloc.stop()
        self.assertGreater(result['bytes'],24*1024*1024)
        self.assertLess(peak,8*1024*1024)


if __name__=='__main__':unittest.main()
