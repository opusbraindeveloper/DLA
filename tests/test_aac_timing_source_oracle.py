from copy import deepcopy
from dataclasses import replace
from fractions import Fraction
import hashlib
import json
from pathlib import Path
import unittest

from research.media.aac_presentation_oracle import (
    AACOracleError, AACPacket, AACPresentationExpectation, verify_presentation)
from research.media.aac_timing_source_oracle import (
    AACTimingOracleError, compare_timing_sources)


RESULT = Path(__file__).with_name('fixtures') / 'j4-aac-timing-result.json'
RESULT_SHA256 = '89ac73873c1a036b6d54510df9669e409d5aa2cb35252e4060eb02bf10c43022'


def frozen_receipt():
    raw = RESULT.read_bytes()
    if hashlib.sha256(raw).hexdigest() != RESULT_SHA256:
        raise AssertionError('frozen J4 timing result hash differs')
    value = json.loads(raw)
    value['oracle_fixture_label'] = 'real_j4_research_evidence_unsupported'
    return value


def synthetic_receipt():
    return {
        'oracle_fixture_label': 'synthetic_comparator_positive_not_real_aac',
        'fixture': {'mpd_timescale': 100},
        'observed': {
            'init': {'mdhd': {'timescale': 100}},
            'stream': {'time_base': '1/100'},
            'mpd': {
                'media_presentation_duration': '1/25',
                'segment_timeline_ticks': [2, 2],
                'segment_timeline_sum_ticks': 4,
            },
            'packets': [
                {'ordinal': index, 'pts': index, 'dts': index,
                 'ffprobe_duration': 1, 'container_duration': 1,
                 'container_duration_source': 'trun.sample_duration',
                 'payload_sha256': f'{index+1:064x}'}
                for index in range(4)
            ],
        },
    }


class AACTimingSourceOracleTests(unittest.TestCase):
    def test_frozen_sources_keep_three_exact_conflicts_unresolved(self):
        result = compare_timing_sources(frozen_receipt())
        self.assertEqual(result.global_mpd_duration.value, Fraction(1, 10))
        self.assertEqual(result.timeline_duration.value, Fraction(4, 25))
        self.assertEqual(result.global_mpd_duration.provenance,
                         'mpd.mediaPresentationDuration')
        self.assertEqual(result.timeline_duration.provenance,
                         'mpd.SegmentTimeline.sum')
        self.assertEqual([(item.kind, item.packet_ordinal) for item in result.conflicts], [
            ('mpd_global_vs_timeline', None),
            ('ffprobe_duration_missing', 0),
            ('ffprobe_vs_container_duration', 8),
        ])
        self.assertIsNone(result.packets[0].ffprobe_duration.value)
        self.assertEqual(result.packets[0].container_duration.value, 1024)
        self.assertEqual(result.packets[0].container_duration.time_base,
                         Fraction(1, 48000))
        self.assertEqual(result.packets[0].ffprobe_duration.time_base,
                         Fraction(1, 48000))
        self.assertEqual(result.packets[0].skip_samples.value, 1024)
        self.assertEqual(result.packets[-1].ffprobe_duration.value, 1024)
        self.assertEqual(result.packets[-1].container_duration.value, 512)
        self.assertIsNone(result.reconciliation)
        self.assertFalse(result.skip_samples_used_as_duration)
        self.assertFalse(result.real_aac_certified)

    def test_labeled_synthetic_positive_only_proves_comparator(self):
        result = compare_timing_sources(synthetic_receipt())
        self.assertEqual(result.label, 'synthetic_comparator_positive_not_real_aac')
        self.assertEqual(result.conflicts, ())
        self.assertIsNone(result.reconciliation)
        self.assertFalse(result.real_aac_certified)

    def test_ledger_rejects_pts_duration_and_offset_with_identical_payloads(self):
        packets = tuple(AACPacket(f'{index+1:064x}', 10+index, 10+index, 1, ())
                        for index in range(4))
        expected = AACPresentationExpectation(Fraction(1, 100), 10, 14, (2,), packets)
        payloads = tuple(item.payload_sha256 for item in packets)
        cases = []
        changed = list(packets);changed[1] = replace(changed[1], pts=12)
        cases.append(tuple(changed))
        changed = list(packets)
        changed[1] = replace(changed[1], duration=2)
        changed[2] = replace(changed[2], duration=0)
        cases.append(tuple(changed))
        cases.append(tuple(replace(item, pts=item.pts-10, dts=item.dts-10)
                           for item in packets))
        for changed in cases:
            with self.subTest(changed=changed):
                self.assertEqual(tuple(item.payload_sha256 for item in changed), payloads)
                with self.assertRaisesRegex(AACOracleError, 'packet_mismatch'):
                    verify_presentation(expected, time_base=Fraction(1, 100),
                        presentation_start=10, presentation_end=14, packets=changed)

    def test_missing_container_provenance_fails_closed(self):
        value = deepcopy(synthetic_receipt())
        value['observed']['packets'][0]['container_duration_source'] = ''
        with self.assertRaisesRegex(AACTimingOracleError, 'provenance_missing'):
            compare_timing_sources(value)

    def test_different_bases_do_not_hide_equal_integer_duration_conflict(self):
        value = frozen_receipt()
        value['observed']['stream']['time_base'] = '1/96000'
        value['observed']['packets'][-1]['ffprobe_duration'] = 512
        result = compare_timing_sources(value)
        self.assertIn(('container_vs_ffprobe_time_base', None),
            [(item.kind, item.packet_ordinal) for item in result.conflicts])
        self.assertIn(('ffprobe_vs_container_duration', 8),
            [(item.kind, item.packet_ordinal) for item in result.conflicts])
        final = result.packets[-1]
        self.assertEqual(final.ffprobe_duration.value, 512)
        self.assertEqual(final.container_duration.value, 512)
        self.assertEqual(final.ffprobe_duration.time_base, Fraction(1, 96000))
        self.assertEqual(final.container_duration.time_base, Fraction(1, 48000))
        self.assertNotEqual(final.ffprobe_duration.value*final.ffprobe_duration.time_base,
                            final.container_duration.value*final.container_duration.time_base)

    def test_missing_explicit_time_base_fails_closed(self):
        for path in (('stream', 'time_base'), ('init', 'mdhd', 'timescale')):
            value = synthetic_receipt()
            target = value['observed']
            for part in path[:-1]:
                target = target[part]
            del target[path[-1]]
            with self.subTest(path=path), self.assertRaisesRegex(
                    AACTimingOracleError, 'time_base_missing'):
                compare_timing_sources(value)


if __name__ == '__main__':
    unittest.main()
