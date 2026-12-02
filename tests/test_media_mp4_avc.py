import hashlib
import struct
import unittest

from drive_downloader.media_merge import MediaMergeError
from drive_downloader.media_mp4_avc import inspect_avc_configuration


def unit(data):
    return struct.pack('>H',len(data))+data


def config(profile=66,length=4):
    return bytes([1,profile,0,31,0xfc|(length-1),0xe1])+unit(b'\x67\x42\0\x1f\x80')+b'\1'+unit(b'\x68\x80')


class AVCConfigurationTests(unittest.TestCase):
    def test_spans_lengths_and_exact_hash(self):
        for length in (1,2,4):
            data=config(length=length)
            result=inspect_avc_configuration(data)
            self.assertEqual(result.nal_length_bytes,length)
            self.assertEqual(result.sha256,hashlib.sha256(data).hexdigest())
            self.assertEqual([data[a:b] for a,b in result.sequence_parameters],[b'\x67\x42\0\x1f\x80'])
            self.assertEqual([data[a:b] for a,b in result.picture_parameters],[b'\x68\x80'])
            self.assertEqual((result.profile,result.compatibility,result.level),(66,0,31))
            self.assertIsNone(result.chroma_format)

    def test_high_profile_extension_and_legacy_absence(self):
        base=config(profile=100)
        self.assertIsNone(inspect_avc_configuration(base).luma_depth)
        data=base+b'\xfd\xfa\xfa\1'+unit(b'\x6d\x80')
        result=inspect_avc_configuration(data)
        self.assertEqual((result.chroma_format,result.luma_depth,result.chroma_depth),(1,10,10))
        self.assertEqual([data[a:b] for a,b in result.sequence_extensions],[b'\x6d\x80'])

    def test_multiple_and_empty_arrays_preserved_without_semantic_approval(self):
        empty=b'\1\x64\0\x1f\xff\xe0\0'
        self.assertEqual(inspect_avc_configuration(empty).sequence_parameters,())
        data=empty[:5]+b'\xe2'+unit(b'\x67abc')+unit(b'\x67def')+b'\2'+unit(b'\x68a')+unit(b'\x68b')
        result=inspect_avc_configuration(data)
        self.assertEqual(len(result.sequence_parameters),2)
        self.assertEqual(len(result.picture_parameters),2)

    def test_every_truncation_rejected(self):
        data=config()
        for size in range(len(data)):
            with self.subTest(size=size),self.assertRaises(MediaMergeError):
                inspect_avc_configuration(data[:size])

    def test_bad_headers_lengths_counts_and_nal_types(self):
        original=config()
        for index,value in ((0,2),(4,0),(4,0xfe),(5,1),(5,0xff),
                            (6,255),(7,0),(8,0xe7),(8,0x07),(8,0x68),
                            (13,2),(16,0x67)):
            data=bytearray(original);data[index]=value
            with self.subTest(index=index,value=value),self.assertRaises(MediaMergeError):
                inspect_avc_configuration(bytes(data))
        for data in (original+b'x',config(profile=100)+b'\0'*4,
                     config(profile=100)+b'\xfd\xf8\xf8\1',
                     original+b'\xfd\xf8\xf8\0'):
            with self.subTest(data=data),self.assertRaises(MediaMergeError):inspect_avc_configuration(data)

    def test_bounded_input_types_and_short_nals(self):
        for data in (None,bytearray(config()),b'x'*(8*1024*1024+1),
                     config()[:6]+unit(b'\x67')+b'\0',
                     config()[:6]+unit(b'\x67abc')+b'\1'+unit(b'\x68')):
            with self.assertRaises(MediaMergeError):inspect_avc_configuration(data)


if __name__=='__main__':unittest.main()
