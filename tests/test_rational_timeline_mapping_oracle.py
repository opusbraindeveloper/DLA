from copy import deepcopy
from fractions import Fraction
import hashlib
import json
import unittest

from research.media.rational_timeline_mapping_oracle import (
    RationalMappingRejected, assess_frozen_declarations, map_supported_subset)


from tests.test_aac_timing_source_oracle import RESULT as REAL_RESULT, RESULT_SHA256 as REAL_SHA256


def synthetic_contract():
    return {
        'label': 'synthetic_rational_mapping_control_not_real_media',
        'mpd': {'global_duration': '2', 'provenance': 'synthetic.mpd@duration'},
        'period': {'start': '1/2', 'duration': '3/2',
                   'provenance': 'synthetic.Period[0]'},
        'timeline': {'timescale': 1000, 'presentation_time_offset': 200,
                     'segments': [
                         {'start': 200, 'duration': 500},
                         {'start': 700, 'duration': 500},
                         {'start': 1200, 'duration': 500},
                     ], 'provenance': 'synthetic.SegmentTimeline'},
        'edit_list': {'movie_timescale': 1000,
                      'entries': [{'segment_duration': 1500,
                                   'media_time': 24000, 'rate': '1/1'}],
                      'provenance': 'synthetic.elst'},
        'media': {'timescale': 48000, 'decode_start': 24000,
                  'decode_end': 96000, 'provenance': 'synthetic.mdhd+samples'},
    }


class RationalTimelineMappingOracleTests(unittest.TestCase):
    def test_synthetic_positive_matches_independently_calculated_rationals(self):
        result = map_supported_subset(synthetic_contract())
        expected = (
            (Fraction(1, 2), Fraction(1), Fraction(24000), Fraction(48000)),
            (Fraction(1), Fraction(3, 2), Fraction(48000), Fraction(72000)),
            (Fraction(3, 2), Fraction(2), Fraction(72000), Fraction(96000)),
        )
        self.assertEqual(tuple((x.global_start, x.global_end, x.media_start, x.media_end)
                               for x in result.segments), expected)
        self.assertEqual(result.status, 'partial_structural_mapping')
        self.assertEqual(result.label, 'synthetic_rational_mapping_control_not_real_media')
        self.assertTrue(all(value is False for _, value in result.guarantees))

    def test_real_frozen_conflict_remains_rejected_not_positive(self):
        raw = REAL_RESULT.read_bytes()
        self.assertEqual(hashlib.sha256(raw).hexdigest(), REAL_SHA256)
        result = assess_frozen_declarations(json.loads(raw),
            label='real_j4_fixture_unsupported', result_sha256=REAL_SHA256)
        self.assertEqual(result.status, 'rejected_conflict')
        self.assertEqual(result.conflicts, ('mpd_global_vs_timeline',))
        evidence = {(item.domain, item.unit): item.value for item in result.evidence}
        self.assertEqual(evidence[('MPD-global', 'seconds-rational')], Fraction(1, 10))
        self.assertEqual(evidence[('SegmentTimeline-source-durations', 'timeline-ticks')],
                         (3072, 4096, 512))
        self.assertEqual(evidence[('SegmentTimeline-timescale',
                                   'timeline-ticks-per-second')], 48000)
        self.assertEqual(evidence[('SegmentTimeline-global-duration',
                                   'seconds-rational')], Fraction(4, 25))
        self.assertEqual(result.segments, ())
        self.assertIn('Period.start', result.missing)
        self.assertTrue(all(value is False for _, value in result.guarantees))

    def test_units_and_origin_must_be_explicit_and_exact(self):
        value = synthetic_contract();value['timeline']['timescale'] = 0
        with self.assertRaisesRegex(RationalMappingRejected, 'mapping_units_invalid'):
            map_supported_subset(value)
        value = synthetic_contract();value['timeline']['presentation_time_offset'] = 0
        with self.assertRaisesRegex(RationalMappingRejected, 'timeline_origin_mismatch'):
            map_supported_subset(value)

    def test_evidence_keeps_1000_and_48000_scales_and_components_separate(self):
        result = map_supported_subset(synthetic_contract())
        evidence = {(item.domain, item.unit): item for item in result.evidence}
        self.assertEqual(evidence[('SegmentTimeline-timescale',
                                   'timeline-ticks-per-second')].value, 1000)
        self.assertEqual(evidence[('SegmentTimeline-source-intervals',
                                   'timeline-ticks')].value,
                         ((200, 700), (700, 1200), (1200, 1700)))
        self.assertEqual(evidence[('SegmentTimeline-global-intervals',
                                   'seconds-rational')].value,
                         ((Fraction(1, 2), Fraction(1)),
                          (Fraction(1), Fraction(3, 2)),
                          (Fraction(3, 2), Fraction(2))))
        self.assertEqual(evidence[('edit-list-segment-duration',
                                   'movie-ticks')].value, 1500)
        self.assertEqual(evidence[('edit-list-movie-timescale',
                                   'movie-ticks-per-second')].value, 1000)
        self.assertEqual(evidence[('edit-list-media-time', 'media-ticks')].value, 24000)
        self.assertEqual(evidence[('edit-list-rate',
                                   'dimensionless-rational')].value, Fraction(1))
        self.assertEqual(evidence[('media-timescale',
                                   'media-ticks-per-second')].value, 48000)
        self.assertEqual(evidence[('media-decode-interval',
                                   'media-ticks')].value, (24000, 96000))
        self.assertEqual(evidence[('SegmentTimeline-source-intervals',
                                   'timeline-ticks')].provenance,
                         'synthetic.SegmentTimeline')
        self.assertEqual(evidence[('media-decode-interval', 'media-ticks')].provenance,
                         'synthetic.mdhd+samples')

    def test_period_clipping_and_global_contradiction_reject(self):
        value = synthetic_contract();value['timeline']['segments'][-1]['duration'] = 600
        with self.assertRaisesRegex(RationalMappingRejected,
                                    'timeline_period_clipping_unsupported'):
            map_supported_subset(value)
        value = synthetic_contract();value['mpd']['global_duration'] = '21/10'
        with self.assertRaisesRegex(RationalMappingRejected,
                                    'global_period_duration_conflict'):
            map_supported_subset(value)

    def test_edit_list_ambiguous_and_unsupported_reject(self):
        value = synthetic_contract();value['edit_list']['entries'].append(
            deepcopy(value['edit_list']['entries'][0]))
        with self.assertRaisesRegex(RationalMappingRejected, 'edit_list_ambiguous'):
            map_supported_subset(value)
        for change in ({'rate': '0/1'}, {'media_time': -1}):
            value = synthetic_contract();value['edit_list']['entries'][0].update(change)
            with self.subTest(change=change), self.assertRaisesRegex(
                    RationalMappingRejected, 'edit_list_unsupported'):
                map_supported_subset(value)

    def test_missing_mapping_evidence_names_the_absent_datum(self):
        value = synthetic_contract();del value['period']['duration']
        with self.assertRaisesRegex(RationalMappingRejected,
                                    'mapping_evidence_missing:duration') as raised:
            map_supported_subset(value)
        self.assertEqual(raised.exception.missing, ('duration',))


if __name__ == '__main__':
    unittest.main()
