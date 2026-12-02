from fractions import Fraction as F
import unittest
from unittest.mock import patch

from drive_downloader.media_dash import DASHPlanError, index_resource, parse_mpd, plan_representation
from drive_downloader.media_dash_timeline import DASHTimelineError
from tests.test_media_dash import BASE, TEMPLATE, mpd
from tests.test_media_dash_sidx import make_sidx


def representation(addressing, duration='PT6S'):
    body = mpd(template=addressing).replace(b'PT6S', duration.encode())
    return parse_mpd(body, BASE).representations[0]


class DASHAddressingTests(unittest.TestCase):
    def test_simple_template_offset_delta_and_time_substitution(self):
        rep = representation('''<SegmentTemplate timescale="1000" presentationTimeOffset="900"
          eptDelta="-500" duration="4001" startNumber="800"
          media="$Number$-$Time$.m4s" initialization="init.mp4"/>''', 'PT900S')
        plan = plan_representation(rep)
        self.assertTrue(plan.nominal_timing)
        self.assertEqual(len(plan.segments), 226)
        first, last = plan.segments[0], plan.segments[-1]
        self.assertEqual(first.timing.sample_time, 400)
        self.assertEqual(first.timing.presentation_start, F(-1, 2))
        self.assertEqual(first.timing.visible_start, 0)
        self.assertTrue(first.resource.url.endswith('/800-900.m4s'))
        self.assertEqual(last.timing.visible_end, 900)
        self.assertEqual(last.timing.number, 1025)

    def test_simple_template_defaults_and_final_clip(self):
        plan = plan_representation(representation('<SegmentTemplate duration="4" media="$Number$.m4s"/>'))
        self.assertEqual([s.timing.number for s in plan.segments], [1, 2])
        self.assertEqual(plan.segments[-1].timing.presentation_end, 8)
        self.assertEqual(plan.segments[-1].timing.visible_end, 6)

    def test_simple_positive_delta_retains_initial_gap(self):
        plan = plan_representation(representation('<SegmentTemplate duration="2" eptDelta="1" media="$Time$.m4s"/>'))
        self.assertEqual(plan.segments[0].timing.visible_start, 1)
        self.assertTrue(plan.segments[0].resource.url.endswith('/0.m4s'))

    def test_simple_limits_and_conflicting_inheritance(self):
        for attrs in ('duration="0"', 'duration="1" timescale="0"',
                      'duration="1" eptDelta="-2"', 'duration="1" eptDelta="7"'):
            with self.subTest(attrs=attrs), self.assertRaises((DASHPlanError, DASHTimelineError)):
                plan_representation(representation('<SegmentTemplate ' + attrs + ' media="$Time$.m4s"/>'))
        with self.assertRaises(DASHTimelineError):
            plan_representation(representation('<SegmentTemplate duration="1" media="$Number$.m4s"/>', 'PT10001S'))
        content = TEMPLATE + '<AdaptationSet><Representation id="v" bandwidth="1"><SegmentTemplate duration="20"/></Representation></AdaptationSet>'
        with self.assertRaisesRegex(DASHPlanError, 'conflicting_timing'):
            parse_mpd(mpd(content), BASE)

    def test_list_range_mapping_preserves_invisible_reference_number(self):
        rep = representation('''<SegmentList timescale="1" presentationTimeOffset="2" startNumber="5">
          <Initialization sourceURL="file.mp4" range="0-19"/>
          <SegmentTimeline><S t="0" d="2" r="3"/></SegmentTimeline>
          <SegmentURL media="file.mp4" mediaRange="20-29"/>
          <SegmentURL media="file.mp4" mediaRange="30-39"/>
          <SegmentURL media="file.mp4" mediaRange="40-49"/>
          <SegmentURL media="file.mp4" mediaRange="50-59"/>
        </SegmentList>''')
        plan = plan_representation(rep)
        self.assertFalse(plan.nominal_timing)
        self.assertEqual([s.timing.number for s in plan.segments], [6, 7, 8])
        self.assertEqual([s.resource.offset for s in plan.segments], [30, 40, 50])
        self.assertEqual(plan.segments[0].initialization.length, 20)

    def test_list_duration_uses_list_number_one_origin(self):
        rep = representation('''<SegmentList duration="2" startNumber="2" presentationTimeOffset="20">
          <SegmentURL media="a.m4s"/><SegmentURL media="b.m4s"/>
        </SegmentList>''')
        plan = plan_representation(rep)
        self.assertTrue(plan.nominal_timing)
        self.assertEqual([s.timing.presentation_start for s in plan.segments], [2, 4])
        self.assertEqual([s.timing.sample_time for s in plan.segments], [22, 24])

    def test_list_cardinality_does_not_truncate_or_zip_silently(self):
        for count in (1, 4):
            urls = ''.join(f'<SegmentURL media="{i}.m4s"/>' for i in range(count))
            rep = representation('<SegmentList><SegmentTimeline><S d="2" r="2"/></SegmentTimeline>' + urls + '</SegmentList>')
            with self.subTest(count=count), self.assertRaisesRegex(DASHPlanError, 'list_timeline_count'):
                plan_representation(rep)

    def test_list_inheritance_override_and_mode_replacement(self):
        content = '''<BaseURL>file.mp4</BaseURL><SegmentList duration="2">
            <Initialization range="0-9"/><SegmentURL mediaRange="10-19"/>
          </SegmentList><AdaptationSet><Representation id="v" bandwidth="1">
            <SegmentList><SegmentURL mediaRange="20-29"/><SegmentURL mediaRange="30-39"/></SegmentList>
          </Representation></AdaptationSet>'''
        rep = parse_mpd(mpd(content), BASE).representations[0]
        plan = plan_representation(rep)
        self.assertEqual([s.resource.offset for s in plan.segments], [20, 30])
        self.assertEqual(plan.segments[0].initialization.offset, 0)
        content = content.replace('<SegmentList><SegmentURL mediaRange="20-29"/><SegmentURL mediaRange="30-39"/></SegmentList>', '<SegmentTemplate media="$Number$.m4s" duration="3"/>')
        plan = plan_representation(parse_mpd(mpd(content), BASE).representations[0])
        self.assertEqual(len(plan.segments), 2)
        self.assertIsNone(plan.segments[0].initialization)

    def test_bad_ranges_and_overlap_are_not_accepted(self):
        for value in ('1-0', '0-', '-99', '0-1,4-5', '0-9223372036854775807'):
            rep = representation('<SegmentList duration="6"><SegmentURL media="file.mp4" mediaRange="' + value + '"/></SegmentList>')
            with self.subTest(value=value), self.assertRaisesRegex(DASHPlanError, 'invalid_range'):
                plan_representation(rep)
        rep = representation('''<SegmentList duration="3"><SegmentURL media="file.mp4" mediaRange="10-29"/>
          <SegmentURL media="file.mp4" mediaRange="20-39"/></SegmentList>''')
        with self.assertRaisesRegex(DASHPlanError, 'overlap'):
            plan_representation(rep)

    def test_unvalidated_range_strings_remain_private(self):
        rep = representation('<SegmentList duration="6"><SegmentURL media="file.mp4" mediaRange="SECRET"/></SegmentList>')
        self.assertNotIn('SECRET', repr(rep))
        with self.assertRaisesRegex(DASHPlanError, 'invalid_range') as error:
            plan_representation(rep)
        self.assertNotIn('SECRET', str(error.exception))

    def test_segmentbase_index_offsets_units_and_sap(self):
        body = make_sidx(timescale=1000, earliest=1000, first_offset=4,
                         entries=((20, 2000, True, 1, 0), (30, 2000, False, 2, 7)))
        rep = representation(f'''<SegmentBase timescale="10" presentationTimeOffset="15" indexRange="20-{19 + len(body)}">
          <Initialization range="0-19"/></SegmentBase>''')
        self.assertEqual(index_resource(rep).offset, 20)
        plan = plan_representation(rep, index_body=body)
        self.assertFalse(plan.nominal_timing)
        self.assertEqual(plan.index_reference_id, 7)
        first, second = plan.segments
        self.assertEqual(first.resource.offset, 20 + len(body) + 4)
        self.assertEqual(second.resource.offset, first.resource.offset + 20)
        self.assertEqual(first.timing.presentation_start, F(-1, 2))
        self.assertEqual(first.timing.visible_start, 0)
        self.assertEqual((first.starts_with_sap, first.sap_type, first.sap_delta_time), (True, 1, 0))
        self.assertEqual(second.sap_delta_time, 7)

    def test_segmentbase_requires_exact_index_body(self):
        body = make_sidx()
        rep = representation(f'<SegmentBase indexRange="0-{len(body)-1}"/>')
        with self.assertRaisesRegex(DASHPlanError, 'index_body_required'):
            plan_representation(rep)
        with self.assertRaisesRegex(DASHPlanError, 'index_body_mismatch'):
            plan_representation(rep, index_body=body[:-1])
        rep = representation('<SegmentBase indexRange="0-3000000"/>')
        with self.assertRaisesRegex(DASHPlanError, 'index_limit'):
            index_resource(rep)

    def test_segmentbase_init_cannot_overlap_index_or_media(self):
        body = make_sidx(earliest=0, entries=((20, 2000, True, 1, 0),))
        rep = representation(f'<SegmentBase indexRange="20-{19+len(body)}"><Initialization range="0-30"/></SegmentBase>')
        with self.assertRaisesRegex(DASHPlanError, 'overlap'):
            plan_representation(rep, index_body=body)

    def test_plan_url_budget_stops_expansion_early(self):
        rep = representation('<SegmentTemplate duration="1" media="$Number$.m4s"/>')
        from drive_downloader.media_dash import expand_template
        with patch('drive_downloader.media_dash.MAX_PLAN_URL_BYTES', 1), patch(
                'drive_downloader.media_dash.expand_template', wraps=expand_template) as expand:
            with self.assertRaisesRegex(DASHPlanError, 'plan_url_limit'):
                plan_representation(rep)
        self.assertEqual(expand.call_count, 1)


if __name__ == '__main__':
    unittest.main()
