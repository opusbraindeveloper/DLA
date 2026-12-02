from dataclasses import replace
from fractions import Fraction
import json
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest

from research.media.aac_presentation_oracle import (
    AACOracleError, AACOracleInsufficientMetadata, expected_presentation,
    period_from_ffprobe, verify_presentation)


FFMPEG = shutil.which('ffmpeg')
FFPROBE = shutil.which('ffprobe')


@unittest.skipUnless(FFMPEG and FFPROBE, 'local FFmpeg fixture unavailable')
class AACPresentationOracleTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.temporary = tempfile.TemporaryDirectory()
        cls.root = Path(cls.temporary.name)
        cls.periods = []
        offset = 2400  # Explicit offset; never inferred from AAC metadata.
        for index, (frequency, duration) in enumerate(((700, '0.10'), (900, '0.13'))):
            path = cls.root/f'period-{index}.m4a'
            subprocess.run([
                FFMPEG, '-v', 'error', '-f', 'lavfi', '-i',
                f'sine=frequency={frequency}:sample_rate=48000:duration={duration}',
                '-c:a', 'aac', '-b:a', '96k', str(path),
            ], check=True, capture_output=True, timeout=20)
            raw = subprocess.check_output([
                FFPROBE, '-v', 'error', '-select_streams', 'a:0',
                '-show_entries',
                'stream=index,codec_type,time_base,start_pts,duration_ts:'
                'packet=stream_index,pts,dts,duration,data_hash,side_data_list:'
                'packet_side_data=side_data_type,skip_samples,discard_padding',
                '-show_packets', '-show_data_hash', 'sha256', '-of', 'json', str(path),
            ], timeout=20)
            period = period_from_ffprobe(raw, presentation_offset=offset)
            cls.periods.append(period)
            offset += period.presentation_duration
        cls.periods = tuple(cls.periods)
        cls.expected = expected_presentation(cls.periods)

    @classmethod
    def tearDownClass(cls):
        cls.temporary.cleanup()

    def verify(self, packets=None, start=None, end=None):
        return verify_presentation(
            self.expected, time_base=Fraction(1, 48000),
            presentation_start=(self.expected.presentation_start if start is None else start),
            presentation_end=(self.expected.presentation_end if end is None else end),
            packets=self.expected.packets if packets is None else packets)

    def test_local_two_period_priming_padding_offset_and_boundary_control(self):
        first = self.periods[0].packets[0]
        last = self.periods[0].packets[-1]
        self.assertIn(('Skip Samples', 1024, 0), first.side_data)
        self.assertEqual((first.pts, first.duration), (-1024, 1024))
        self.assertLess(last.duration, 1024)
        self.assertEqual(self.expected.period_boundaries, (len(self.periods[0].packets),))
        result = self.verify()
        self.assertEqual(result['presentation_start'], 2400)
        self.assertFalse(result['audible_semantics_verified'])
        self.assertFalse(result['integrated_dash_certified'])

    def test_internal_pts_and_duration_changes_fail_with_payload_and_span_unchanged(self):
        packets = list(self.expected.packets)
        packets[2] = replace(packets[2], pts=packets[2].pts+1)
        with self.assertRaisesRegex(AACOracleError, 'packet_mismatch'):
            self.verify(packets)
        packets = list(self.expected.packets)
        packets[2] = replace(packets[2], duration=packets[2].duration+1)
        packets[3] = replace(packets[3], duration=packets[3].duration-1)
        with self.assertRaisesRegex(AACOracleError, 'packet_mismatch'):
            self.verify(packets)

    def test_initial_offset_period_boundary_and_priming_changes_fail_specifically(self):
        with self.assertRaisesRegex(AACOracleError, 'presentation_mismatch'):
            self.verify(start=0, end=self.expected.presentation_end-2400)
        shifted = tuple(replace(packet, pts=packet.pts-2400, dts=packet.dts-2400)
                        for packet in self.expected.packets)
        with self.assertRaisesRegex(AACOracleError, 'packet_mismatch'):
            self.verify(shifted)  # Keep expected bounds intact to reach the ledger check.
        boundary = self.expected.period_boundaries[0]
        packets = list(self.expected.packets)
        packets[boundary] = replace(packets[boundary], pts=packets[boundary].pts+1)
        with self.assertRaisesRegex(AACOracleError, 'packet_mismatch'):
            self.verify(packets)
        packets = list(self.expected.packets)
        packets[0] = replace(packets[0], side_data=())
        with self.assertRaisesRegex(AACOracleError, 'packet_mismatch'):
            self.verify(packets)

    def test_missing_duration_is_insufficient_and_never_filled_from_skip_samples(self):
        value = {
            'streams': [{'index': 0, 'codec_type': 'audio',
                         'time_base': '1/48000', 'duration_ts': 4800}],
            'packets': [{'stream_index': 0, 'pts': -1024, 'dts': -1024,
                         'data_hash': 'SHA256:'+'11'*32,
                         'side_data_list': [{'side_data_type': 'Skip Samples',
                                             'skip_samples': 1024,
                                             'discard_padding': 0}]}],
        }
        with self.assertRaisesRegex(AACOracleInsufficientMetadata,
                                    'metadata_insufficient'):
            period_from_ffprobe(json.dumps(value), presentation_offset=0)


if __name__ == '__main__':
    unittest.main()
