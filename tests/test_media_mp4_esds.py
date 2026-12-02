import hashlib
import struct
import unittest

from drive_downloader.media_merge import MediaMergeError
from drive_downloader.media_mp4_esds import inspect_es_configuration


def descriptor(tag, data, padded=False):
    size=len(data)
    values=[size & 127]
    size >>= 7
    while size:
        values.insert(0,128|(size & 127));size >>= 7
    if padded:
        values=[128]*(4-len(values))+values
    return bytes([tag,*values])+data


def record(extra=b'',flags=0,specific=b'\x11\x90',padded=False):
    dsi=b'' if specific is None else descriptor(5,specific,padded)
    decoder=b'\x40\x15'+b'\0\x10\0'+struct.pack('>II',128000,96000)+dsi
    body=struct.pack('>HB',7,flags)+extra+descriptor(4,decoder,padded)+descriptor(6,b'\2',padded)
    return b'\0'*4+descriptor(3,body,padded)


class ESConfigurationTests(unittest.TestCase):
    def test_fields_payload_spans_and_padded_lengths(self):
        for padded in (False,True):
            data=record(padded=padded);result=inspect_es_configuration(data)
            self.assertEqual((result.es_id,result.object_type,result.stream_type),(7,64,5))
            self.assertEqual((result.buffer_bytes,result.max_bitrate,result.average_bitrate),(4096,128000,96000))
            self.assertFalse(result.upstream)
            a,b=result.decoder_specific;self.assertEqual(data[a:b],b'\x11\x90')
            a,b=result.sl_configuration;self.assertEqual(data[a:b],b'\2')
            self.assertEqual(result.sha256,hashlib.sha256(data).hexdigest())

    def test_dependency_ocr_and_priority_are_reported_not_approved(self):
        result=inspect_es_configuration(record(struct.pack('>HH',21,22),flags=0xa7))
        self.assertEqual((result.depends_on_es_id,result.ocr_es_id,result.priority),(21,22,7))

    def test_optional_decoder_payload_and_long_lengths(self):
        self.assertIsNone(inspect_es_configuration(record(specific=None)).decoder_specific)
        data=record(specific=b'a'*300)
        a,b=inspect_es_configuration(data).decoder_specific
        self.assertEqual(data[a:b],b'a'*300)

    def test_url_indirection_rejects_without_leaking_private_value(self):
        with self.assertRaisesRegex(MediaMergeError,'external_reference_unsupported') as error:
            inspect_es_configuration(record(b'\x12https://private/',flags=64))
        self.assertNotIn('private',str(error.exception))

    def test_every_truncation_and_trailing_bytes_reject(self):
        data=record(padded=True)
        for size in range(len(data)):
            with self.subTest(size=size),self.assertRaises(MediaMergeError):
                inspect_es_configuration(data[:size])
        with self.assertRaises(MediaMergeError):inspect_es_configuration(data+b'x')

    def test_invalid_length_continuations_versions_flags_and_tags(self):
        for data in (b'\0'*4+b'\3\x80\x80\x80\x80\0',
                     b'\1'+record()[1:],b'\0\0\0\1'+record()[4:],
                     b'\0'*4+descriptor(4,b'abc'),record(specific=b'')):
            with self.subTest(data=data),self.assertRaises(MediaMergeError):inspect_es_configuration(data)
        data=bytearray(record());data[12]&=254
        with self.assertRaises(MediaMergeError):inspect_es_configuration(bytes(data))

    def test_unknown_and_duplicate_nested_descriptors_reject(self):
        decoder=b'\x40\x15'+b'\0'*11
        for child in (descriptor(99,b'x'),descriptor(5,b'a')*2):
            data=b'\0'*4+descriptor(3,b'\0\1\0'+descriptor(4,decoder+child)+descriptor(6,b'\2'))
            with self.assertRaises(MediaMergeError):inspect_es_configuration(data)
        for sl in (b'',descriptor(6,b''),descriptor(6,b'\2')*2,descriptor(99,b'x')):
            data=b'\0'*4+descriptor(3,b'\0\1\0'+descriptor(4,decoder)+sl)
            with self.assertRaises(MediaMergeError):inspect_es_configuration(data)

    def test_bounded_immutable_input(self):
        for data in (None,bytearray(record()),b'x'*(8*1024*1024+1)):
            with self.assertRaises(MediaMergeError):inspect_es_configuration(data)


if __name__=='__main__':unittest.main()
