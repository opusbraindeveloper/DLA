import hashlib
import os
from pathlib import Path
import shutil
import struct
import subprocess
import tempfile
import threading
import unittest
from unittest.mock import patch

from drive_downloader.media_mp4 import _Reader
from drive_downloader.media_mp4_descriptions import inspect_local_descriptions
from drive_downloader.media_mp4_avc import inspect_avc_configuration
from drive_downloader.media_mp4_esds import inspect_es_configuration
from drive_downloader.media_merge import MediaMergeError
from drive_downloader.media_process import WorkerError
from tests.test_media_mp4 import box


def table(*entries):return b'\0'*4+struct.pack('>I',len(entries))+b''.join(entries)


def local_refs(count=1):return table(*(box(b'url ',b'\0\0\0\1') for _ in range(count)))


def visual(kind=b'avc1',ref=1,extensions=b'',extended=False):
    prefix=b'\0'*6+struct.pack('>H',ref)+b'\0'*70
    return box(kind,prefix+extensions,extended=extended)


def audio(version=0,ref=1,extensions=b'',extra=b''):
    prefix=bytearray(b'\0'*6+struct.pack('>H',ref)+b'\0'*20)
    struct.pack_into('>H',prefix,8,version)
    if version==1:prefix.extend(b'\0'*16)
    if version==2:prefix.extend(struct.pack('>I',72+len(extra))+b'\0'*32+extra)
    return box(b'mp4a',bytes(prefix)+extensions)


class DescriptionTests(unittest.TestCase):
    def inspect(self,entry=None,refs=None,handler=b'vide',**kw):
        return inspect_local_descriptions(table(visual() if entry is None else entry),
            local_refs() if refs is None else refs,handler,**kw)

    def test_visual_entry_binding_and_relative_extension_offsets(self):
        data=table(visual(extensions=box(b'avcC',b'opaque codec config')))
        result=inspect_local_descriptions(data,local_refs(),b'vide')
        entry=result.entries[0]
        self.assertEqual(entry.fields_size,78);self.assertEqual(entry.data_reference_index,1)
        self.assertEqual(entry.entry.kind,b'avc1')
        child=entry.extensions[0]
        self.assertEqual(data[child.payload:child.end],b'opaque codec config')
        self.assertEqual(result.stsd_sha256,hashlib.sha256(data).hexdigest())

    def test_audio_prefix_versions_and_v2_extension(self):
        for version,size in ((0,28),(1,44),(2,68)):
            result=self.inspect(audio(version,extensions=box(b'esds',b'opaque'),extra=b'abcd' if version==2 else b''),handler=b'soun')
            entry=result.entries[0]
            self.assertEqual(entry.audio_version,version);self.assertEqual(entry.fields_size,size)
            self.assertEqual([child.kind for child in entry.extensions],[b'esds'])

    def test_multiple_actual_descriptions_and_references(self):
        data=table(visual(ref=1),visual(ref=2,extended=True))
        result=inspect_local_descriptions(data,local_refs(2),b'vide')
        self.assertEqual(result.data_reference_count,2)
        self.assertEqual([item.data_reference_index for item in result.entries],[1,2])

    def test_empty_description_and_reference_tables(self):
        result=inspect_local_descriptions(table(),table(),b'vide')
        self.assertEqual(result.entries,());self.assertEqual(result.data_reference_count,0)

    def test_external_and_unknown_references_are_never_followed(self):
        for reference,code in ((box(b'url ',b'\0'*4+b'https://secret.invalid/path\0'),'external_reference'),
                               (box(b'urn ',b'\0'*4+b'name\0file:///private\0'),'data_reference'),
                               (box(b'alis',b'\0'*4+b'alias'),'data_reference')):
            with self.subTest(reference=reference[:8]),self.assertRaisesRegex(MediaMergeError,code):
                self.inspect(refs=table(reference))
        # Even an unused external reference is not approved for a local rewrite.
        with self.assertRaisesRegex(MediaMergeError,'external_reference'):
            self.inspect(refs=table(box(b'url ',b'\0\0\0\1'),box(b'url ',b'\0'*4+b'x\0')))

    def test_reference_index_flags_versions_and_extra_payload(self):
        for index in (0,2):
            with self.subTest(index=index),self.assertRaisesRegex(MediaMergeError,'data_reference_index'):
                self.inspect(visual(ref=index))
        for payload in (b'\0\0\0\3',b'\1\0\0\1',b'\0\0\0\1extra',b'\0'):
            with self.subTest(payload=payload),self.assertRaises(MediaMergeError):
                self.inspect(refs=table(box(b'url ',payload)))

    def test_declared_counts_must_match_bounded_entries(self):
        for data in (b'\0'*8+visual(),b'\0'*4+struct.pack('>I',2)+visual(),table(visual())+b'junk'):
            with self.subTest(data=data[:8]),self.assertRaises(MediaMergeError):
                inspect_local_descriptions(data,local_refs(),b'vide')
        with self.assertRaisesRegex(MediaMergeError,'description_limit'):
            inspect_local_descriptions(b'\0'*4+struct.pack('>I',1025),local_refs(),b'vide')

    def test_protected_entries_and_nested_wave_protection_reject(self):
        for kind in (b'encv',b'enca',b'drms'):
            with self.subTest(kind=kind),self.assertRaisesRegex(MediaMergeError,'protection_unsupported'):
                self.inspect(visual(kind))
        for child in (box(b'sinf',b''),box(b'wave',box(b'sinf',b'')),box(b'wave',box(b'wave',box(b'tenc',b'')))):
            with self.subTest(child=child[:8]),self.assertRaisesRegex(MediaMergeError,'protection_unsupported'):
                self.inspect(audio(extensions=child),handler=b'soun')

    def test_opaque_codec_payload_is_not_searched_for_box_names(self):
        result=self.inspect(visual(extensions=box(b'avcC',b'sinf and uuid are opaque bytes here')))
        self.assertEqual([child.kind for child in result.entries[0].extensions],[b'avcC'])

    def test_wave_inventory_and_uuid_refusal(self):
        result=self.inspect(audio(extensions=box(b'wave',box(b'frma',b'mp4a')+box(b'esds',b'config'))),handler=b'soun')
        self.assertEqual([item.kind for item in result.entries[0].extensions],[b'wave',b'frma',b'esds'])
        with self.assertRaisesRegex(MediaMergeError,'extension_unsupported'):
            self.inspect(visual(extensions=box(b'uuid',b'x'*16)))

    def test_short_prefix_malformed_children_and_audio_versions(self):
        for entry in (box(b'avc1',b'\0'*8),visual(extensions=b'partial'),
                      visual(extensions=struct.pack('>I4s',0,b'avcC'))):
            with self.subTest(entry=entry[:8]),self.assertRaises(MediaMergeError):self.inspect(entry)
        with self.assertRaisesRegex(MediaMergeError,'audio_entry_version'):
            self.inspect(audio(3),handler=b'soun')
        for declared in (0,71,0xffffffff):
            entry=bytearray(audio(2));struct.pack_into('>I',entry,8+28,declared)
            with self.subTest(declared=declared),self.assertRaises(MediaMergeError):
                self.inspect(bytes(entry),handler=b'soun')

    def test_depth_budget_cancellation_and_deadline(self):
        child=box(b'esds',b'')
        for _ in range(9):child=box(b'wave',child)
        with self.assertRaisesRegex(MediaMergeError,'extension_depth_limit'):
            self.inspect(audio(extensions=child),handler=b'soun')
        with self.assertRaisesRegex(MediaMergeError,'metadata_limit'):
            inspect_local_descriptions(b'\0'*(8*1024*1024+1),local_refs(),b'vide')
        event=threading.Event();event.set()
        with self.assertRaisesRegex(WorkerError,'cancelled'):self.inspect(cancel_event=event)
        with patch('drive_downloader.media_mp4_descriptions.time.monotonic',side_effect=[0,2]):
            with self.assertRaisesRegex(WorkerError,'timeout'):self.inspect(timeout=1)
        class Cancel:
            calls=0
            def is_set(self):
                self.calls+=1
                return self.calls>=12
        with self.assertRaisesRegex(WorkerError,'cancelled'):
            inspect_local_descriptions(table(*(visual() for _ in range(100))),local_refs(),b'vide',cancel_event=Cancel())

    @unittest.skipUnless(shutil.which('ffmpeg'),'FFmpeg required for owned description fixture')
    def test_real_h264_aac_descriptions(self):
        with tempfile.TemporaryDirectory() as temporary:
            path=Path(temporary)/'fixture.mp4'
            subprocess.run(['ffmpeg','-v','error','-f','lavfi','-i','testsrc2=size=160x90:rate=30:duration=1',
                '-f','lavfi','-i','sine=sample_rate=48000:duration=1','-c:v','libx264','-bf','3',
                '-c:a','aac','-shortest',str(path)],check=True,capture_output=True,timeout=30)
            fd=os.open(path,os.O_RDONLY)
            try:
                reader=_Reader(fd,30,None);top=tuple(reader.boxes(0,reader.size,top=True));formats=[]
                for track in reader.children(reader.one(top,b'moov')):
                    if track.kind!=b'trak':continue
                    mdia=reader.children(reader.one(reader.children(track),b'mdia'))
                    handler=reader.read(reader.one(mdia,b'hdlr').payload+8,4)
                    minf=reader.children(reader.one(mdia,b'minf'))
                    dref=reader.one(reader.children(reader.one(minf,b'dinf')),b'dref')
                    stsd=reader.one(reader.children(reader.one(minf,b'stbl')),b'stsd')
                    stsd_payload=reader.read(stsd.payload,stsd.end-stsd.payload)
                    result=inspect_local_descriptions(stsd_payload,
                        reader.read(dref.payload,dref.end-dref.payload),handler)
                    self.assertEqual(result.data_reference_count,1);self.assertEqual(len(result.entries),1)
                    formats.append(result.entries[0].entry.kind)
                    if handler==b'vide':
                        config=next(child for child in result.entries[0].extensions if child.kind==b'avcC')
                        framed=inspect_avc_configuration(stsd_payload[config.payload:config.end])
                        self.assertEqual(framed.nal_length_bytes,4)
                        self.assertTrue(framed.sequence_parameters)
                        self.assertTrue(framed.picture_parameters)
                    else:
                        config=next(child for child in result.entries[0].extensions if child.kind==b'esds')
                        framed=inspect_es_configuration(stsd_payload[config.payload:config.end])
                        self.assertEqual((framed.object_type,framed.stream_type),(64,5))
                        self.assertIsNotNone(framed.decoder_specific)
                        self.assertIsNone(framed.depends_on_es_id)
                self.assertEqual(formats,[b'avc1',b'mp4a']);reader.unchanged()
            finally:os.close(fd)


if __name__=='__main__':unittest.main()
