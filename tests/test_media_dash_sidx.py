import struct
import unittest

from drive_downloader.media_dash_sidx import (
    MAX_BODY_BYTES, MAX_INTEGER, SIDXError, parse_sidx,
)


def make_sidx(*, version=0, reference_id=7, timescale=1000, earliest=10,
              first_offset=5, entries=((20, 30, True, 2, 4),), extended=False,
              flags=0, reserved=0, declared_size=None):
    head = bytearray(b'\0' * (16 if extended else 8))
    head[4:8] = b'sidx'
    head.extend(bytes((version, (flags >> 16) & 255, (flags >> 8) & 255, flags & 255)))
    head.extend(struct.pack('>II', reference_id, timescale))
    if version == 0:
        head.extend(struct.pack('>II', earliest, first_offset))
    else:
        head.extend(struct.pack('>QQ', earliest, first_offset))
    head.extend(struct.pack('>HH', reserved, len(entries)))
    for length, duration, starts, sap_type, delta in entries:
        first = (0x80000000 if length < 0 else 0) | abs(length)
        sap = (int(starts) << 31) | (sap_type << 28) | delta
        head.extend(struct.pack('>III', first, duration, sap))
    size = len(head) if declared_size is None else declared_size
    if extended:
        struct.pack_into('>I', head, 0, 1)
        struct.pack_into('>Q', head, 8, size)
    else:
        struct.pack_into('>I', head, 0, size)
    return bytes(head)


class SIDXTests(unittest.TestCase):
    def test_version_zero_offsets_timing_and_sap(self):
        index = parse_sidx(make_sidx(), offset=100)
        self.assertEqual((index.reference_id, index.timescale,
                          index.earliest_presentation_time), (7, 1000, 10))
        ref = index.references[0]
        self.assertEqual((ref.offset, ref.length, ref.sample_time, ref.duration),
                         (len(make_sidx()) + 5 + 100, 20, 10, 30))
        self.assertTrue(ref.starts_with_sap)
        self.assertEqual((ref.sap_type, ref.sap_delta_time), (2, 4))

    def test_version_one_extended_box_and_sequential_offsets(self):
        body = make_sidx(version=1, earliest=1_000_000, first_offset=9,
                         entries=((3, 4, False, 0, 7), (8, 6, True, 1, 2)),
                         extended=True)
        index = parse_sidx(body, offset=50)
        self.assertEqual(index.earliest_presentation_time, 1_000_000)
        first_start = 50 + len(body) + 9
        self.assertEqual([(r.offset, r.length, r.sample_time, r.duration)
                          for r in index.references],
                         [(first_start, 3, 1_000_000, 4),
                          (first_start + 3, 8, 1_000_004, 6)])
        self.assertEqual((index.references[0].starts_with_sap,
                          index.references[0].sap_type,
                          index.references[0].sap_delta_time), (False, 0, 7))

    def test_zero_first_offset_starts_at_box_end(self):
        body = make_sidx(first_offset=0)
        self.assertEqual(parse_sidx(body).references[0].offset, len(body))

    def test_rejects_every_truncated_prefix(self):
        body = make_sidx(version=1, extended=True)
        for end in range(len(body)):
            with self.subTest(end=end), self.assertRaises(SIDXError):
                parse_sidx(body[:end])

    def test_rejects_box_size_mismatch_and_trailing_bytes(self):
        body = make_sidx()
        for invalid in (body + b'X', body[:-1], make_sidx(declared_size=len(body) + 1),
                        make_sidx(extended=True, declared_size=len(body))):
            with self.subTest(length=len(invalid)), self.assertRaises(SIDXError):
                parse_sidx(invalid)

    def test_rejects_bad_box_header_version_flags_and_reserved(self):
        bodies = [b'\0' * 8, make_sidx(version=2), make_sidx(flags=1),
                  make_sidx(reserved=1)]
        zero_size = bytearray(make_sidx())
        zero_size[:4] = b'\0\0\0\0'
        bodies.append(bytes(zero_size))
        for body in bodies:
            with self.subTest(body=body[:16]), self.assertRaises(SIDXError):
                parse_sidx(body)

    def test_rejects_zero_scale_or_reference_values_and_hierarchy(self):
        bodies = [make_sidx(timescale=0), make_sidx(entries=((0, 1, False, 0, 0),)),
                  make_sidx(entries=((1, 0, False, 0, 0),)),
                  make_sidx(entries=((-1, 1, False, 0, 0),))]
        for body in bodies:
            with self.subTest(body=body), self.assertRaises(SIDXError):
                parse_sidx(body)
        with self.assertRaisesRegex(SIDXError, 'hierarchical'):
            parse_sidx(make_sidx(entries=((-5, 1, False, 0, 0),)))

    def test_count_limit(self):
        body = make_sidx(entries=tuple((1, 1, False, 0, 0)
                                      for _ in range(10_001)))
        with self.assertRaises(SIDXError):
            parse_sidx(body)

    def test_arithmetic_bounds(self):
        cases = [
            (make_sidx(), MAX_INTEGER),
            (make_sidx(first_offset=1), MAX_INTEGER - len(make_sidx()) + 1),
            (make_sidx(entries=((2, 1, False, 0, 0),)), MAX_INTEGER - len(make_sidx()) - 1),
            (make_sidx(version=1, earliest=MAX_INTEGER,
                       entries=((1, 1, False, 0, 0),)), 0),
            (make_sidx(version=1, earliest=MAX_INTEGER + 1), 0),
        ]
        for body, offset in cases:
            with self.subTest(offset=offset), self.assertRaises(SIDXError):
                parse_sidx(body, offset=offset)

    def test_input_types_and_body_limit(self):
        for body, offset in ((bytearray(make_sidx()), 0), (make_sidx(), True),
                             (make_sidx(), -1), (make_sidx(), 1.0),
                             (make_sidx(), MAX_INTEGER + 1),
                             (b'x' * (MAX_BODY_BYTES + 1), 0)):
            with self.subTest(offset=offset), self.assertRaises(SIDXError):
                parse_sidx(body, offset=offset)


if __name__ == '__main__':
    unittest.main()
