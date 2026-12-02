from fractions import Fraction
import unittest
from unittest.mock import patch

from drive_downloader.media_dash import DASHPlanError, parse_mpd, plan_representation
from drive_downloader.media_dash_template import DASHTemplateError
from drive_downloader.media_dash_timeline import DASHTimelineError


BASE = 'https://media.example/manifests/main.mpd?PRIVATE'
TEMPLATE = '''<SegmentTemplate timescale="10" media="$RepresentationID$/$Time$.m4s?SECRET"
 initialization="$RepresentationID$/init.mp4" startNumber="9">
 <SegmentTimeline><S t="0" d="20" r="2"/></SegmentTimeline></SegmentTemplate>'''


def mpd(content=None, *, root_attrs='', period_attrs='', template=TEMPLATE):
    if content is None:
        content = f'''<AdaptationSet id="audio" mimeType="audio/mp4" codecs="mp4a.40.2">
        {template}<Representation id="en" bandwidth="128000"/></AdaptationSet>'''
    return (f'<MPD xmlns="urn:mpeg:dash:schema:mpd:2011" type="static" '
            f'mediaPresentationDuration="PT6S" {root_attrs}><Period {period_attrs}>'
            f'{content}</Period></MPD>').encode()


class DASHManifestTests(unittest.TestCase):
    def test_adaptation_group_keeps_explicit_representation_and_transport(self):
        baseline = plan_representation(parse_mpd(mpd(), BASE).representations[0])
        grouped = mpd().replace(b'<AdaptationSet ', b'<AdaptationSet group="2" ')
        self.assertEqual(plan_representation(parse_mpd(grouped, BASE).representations[0]), baseline)
        for invalid in (b'-1', b'4294967296', b'other'):
            with self.subTest(group=invalid), self.assertRaisesRegex(DASHPlanError, 'dash_invalid_integer'):
                parse_mpd(grouped.replace(b'group="2"', b'group="' + invalid + b'"'), BASE)

    def test_plan_with_exact_times_and_private_urls(self):
        with patch('socket.create_connection', side_effect=AssertionError('no fetch')):
            manifest = parse_mpd(mpd(), BASE)
            rep = manifest.representations[0]
            plan = plan_representation(rep)
        self.assertEqual(rep.key, (0, 0, 0))
        self.assertEqual(rep.adaptation_id, 'audio')
        self.assertEqual(dict(rep.metadata)['codecs'], 'mp4a.40.2')
        self.assertEqual([s.timing.number for s in plan.segments], [9, 10, 11])
        self.assertEqual([s.timing.presentation_start for s in plan.segments], [0, 2, 4])
        self.assertEqual(plan.segments[-1].resource.url,
                         'https://media.example/manifests/en/40.m4s?SECRET')
        self.assertEqual(plan.segments[0].initialization.url,
                         'https://media.example/manifests/en/init.mp4')
        for value in (manifest, rep, plan):
            self.assertNotIn('SECRET', repr(value))
            self.assertNotIn('PRIVATE', repr(value))

    def test_hierarchical_base_and_template_attribute_inheritance(self):
        content = f'''<BaseURL>../assets/</BaseURL>{TEMPLATE}
        <AdaptationSet codecs="avc1.4d401e"><BaseURL>video/</BaseURL>
          <SegmentTemplate presentationTimeOffset="5"/>
          <Representation id="low" bandwidth="100" width="320"><BaseURL>low/</BaseURL>
            <SegmentTemplate media="$Number%03d$.m4s"/>
          </Representation>
          <Representation id="high" bandwidth="200" width="640"/>
        </AdaptationSet>'''
        reps = parse_mpd(mpd(content), BASE).representations
        first, second = map(plan_representation, reps)
        self.assertEqual(first.segments[0].resource.url, 'https://media.example/assets/video/low/009.m4s')
        self.assertEqual(second.segments[0].resource.url, 'https://media.example/assets/video/high/0.m4s?SECRET')
        self.assertEqual(first.segments[0].timing.presentation_start, Fraction(-1, 2))
        self.assertTrue(first.segments[0].timing.requires_clipping)
        self.assertEqual(dict(reps[1].metadata)['width'], '640')

    def test_timeline_override_replaces_not_appends(self):
        content = f'''{TEMPLATE}<AdaptationSet><Representation id="a" bandwidth="1">
          <SegmentTemplate><SegmentTimeline><S t="20" d="40"/></SegmentTimeline></SegmentTemplate>
        </Representation></AdaptationSet>'''
        plan = plan_representation(parse_mpd(mpd(content), BASE).representations[0])
        self.assertEqual(len(plan.segments), 1)
        self.assertEqual(plan.segments[0].timing.sample_time, 20)

    def test_period_identity_and_time_are_not_format_id(self):
        body = mpd().decode()
        period = body[body.index('<Period'):body.index('</Period>') + len('</Period>')]
        body = body.replace('PT6S', 'PT12S').replace(period,
            period.replace('<Period ', '<Period id="first" duration="PT6S" ') +
            period.replace('<Period ', '<Period id="second" '))
        reps = parse_mpd(body.encode(), BASE).representations
        self.assertEqual([r.representation_id for r in reps], ['en', 'en'])
        self.assertEqual([r.key for r in reps], [(0, 0, 0), (1, 0, 0)])
        self.assertEqual([r.period_start for r in reps], [0, 6])
        self.assertEqual(plan_representation(reps[1]).segments[0].timing.presentation_start, 6)

    def test_duration_inferred_from_next_explicit_start(self):
        body = mpd().decode()
        period = body[body.index('<Period'):body.index('</Period>') + len('</Period>')]
        body = body.replace(period, period + period.replace('<Period ', '<Period start="PT3S" '))
        reps = parse_mpd(body.encode(), BASE).representations
        self.assertEqual([r.period_duration for r in reps], [3, 3])
        self.assertEqual(len(plan_representation(reps[0]).segments), 2)
        self.assertEqual(plan_representation(reps[0]).segments[-1].timing.visible_end, 3)

    def test_fractional_period_and_negative_repeat(self):
        body = mpd(template=TEMPLATE.replace('r="2"', 'r="-1"')).replace(b'PT6S', b'PT0.125S')
        rep = parse_mpd(body, BASE).representations[0]
        self.assertEqual(rep.period_duration, Fraction(1, 8))
        self.assertEqual(plan_representation(rep).segments[0].timing.visible_end, Fraction(1, 8))

    def test_missing_ids_remain_absent(self):
        body = mpd().replace(b'id="en" ', b'').replace(b'$RepresentationID$', b'fixed')
        rep = parse_mpd(body, BASE).representations[0]
        self.assertIsNone(rep.representation_id)
        self.assertEqual(len(plan_representation(rep).segments), 3)

    def test_duplicate_ids_and_templates_are_rejected(self):
        bodies = [
            mpd().replace(b'<Representation id="en" bandwidth="128000"/>',
                          b'<Representation id="en" bandwidth="1"/><Representation id="en" bandwidth="2"/>'),
            mpd(template=TEMPLATE + TEMPLATE),
            mpd().replace(b'<SegmentTimeline>', b'<SegmentTimeline/><SegmentTimeline>'),
            mpd().replace(b'id="en"', b'id=""'),
        ]
        for body in bodies:
            with self.subTest(body=body), self.assertRaises(DASHPlanError):
                parse_mpd(body, BASE)

    def test_unsupported_semantics_fail_without_fallback(self):
        bodies = [
            mpd().replace(b'type="static"', b'type="dynamic"'),
            mpd().replace(b'<AdaptationSet ', b'<AdaptationSet xmlns:xlink="http://www.w3.org/1999/xlink" xlink:href="https://SECRET" '),
            mpd().replace(b'<Representation ', b'<ContentProtection/><Representation '),
            mpd(template='<SegmentList/>'),
            mpd(template=TEMPLATE.replace('timescale="10"', 'timescale="10" duration="20"')),
            mpd(template=TEMPLATE.replace('timescale="10"', 'timescale="10" eptDelta="1"')),
            mpd(template=TEMPLATE.replace('<S ', '<S n="12" ')),
            mpd().replace(b'<Representation ', b'<EssentialProperty/><Representation '),
            mpd().replace(b'bandwidth="128000"', b'bandwidth="128000" dependencyId="other"'),
        ]
        for body in bodies:
            with self.subTest(body=body), self.assertRaises(DASHPlanError) as error:
                parse_mpd(body, BASE)
            self.assertNotIn('SECRET', str(error.exception))

    def test_xml_safety_and_limits(self):
        bodies = [b'', b'not XML', b'\xff', b'<MPD/>',
            b'<!DOCTYPE MPD [<!ENTITY x "SECRET">]>' + mpd(),
            b'<!DOCTYPE MPD SYSTEM "file:///SECRET">' + mpd(),
            b'<?unsafe SECRET?>' + mpd(), b'x' * (2 * 1024 * 1024 + 1),
            mpd().replace(b'<Period ', b'<Period id="' + b'x' * 16385 + b'" '),
            b'<x>' * 33 + b'</x>' * 33,
        ]
        for body in bodies:
            with self.subTest(prefix=body[:30]), self.assertRaises(DASHPlanError) as error:
                parse_mpd(body, BASE)
            self.assertNotIn('SECRET', str(error.exception))

    def test_unsafe_urls_are_rejected(self):
        for url in ('file:///SECRET', 'https://user:SECRET@example.org/a',
                    'https://example.org:444/SECRET', 'https://example.org/a#SECRET'):
            with self.subTest(url=url), self.assertRaises(DASHPlanError) as error:
                parse_mpd(mpd(), url)
            self.assertNotIn('SECRET', str(error.exception))
        for base in ('file:///SECRET', 'https://user:SECRET@example.org/a'):
            with self.subTest(base=base), self.assertRaises(DASHPlanError):
                parse_mpd(mpd('<BaseURL>' + base + '</BaseURL>'), BASE)

    def test_unbounded_and_invalid_periods(self):
        for body in [mpd().replace(b'mediaPresentationDuration="PT6S"', b''),
                     mpd(period_attrs='duration="PT7S"'),
                     mpd().replace(b'PT6S', b'PT0S'),
                     mpd().replace(b'PT6S', b'P1M'),
                     mpd().replace(b'PT6S', b'PT'),
                     mpd().replace(b'PT6S', b'P1DT')]:
            with self.subTest(body=body), self.assertRaises(DASHPlanError):
                parse_mpd(body, BASE)

    def test_expansion_is_lazy_and_bounded(self):
        manifest = parse_mpd(mpd(template=TEMPLATE.replace('r="2"', 'r="999999999"')), BASE)
        with self.assertRaises(DASHTimelineError):
            plan_representation(manifest.representations[0])

    def test_initialization_cannot_depend_on_segment_number(self):
        body = mpd().replace(b'initialization="$RepresentationID$/init.mp4"',
                             b'initialization="$Number$/init.mp4"')
        with self.assertRaises(DASHTemplateError):
            plan_representation(parse_mpd(body, BASE).representations[0])

    def test_descriptors_are_retained_without_fetching_schema(self):
        body = mpd().replace(b'<Representation ', b'<Role schemeIdUri="urn:mpeg:dash:role:2011" value="main"/><Representation ')
        body = body.replace(b'/></AdaptationSet>', b'><AudioChannelConfiguration schemeIdUri="urn:mpeg:dash:23003:3:audio_channel_configuration:2011" value="2"/></Representation></AdaptationSet>')
        body = body.replace(b'<MPD ', b'<MPD xmlns:xsi="http://www.w3.org/2001/XMLSchema-instance" xsi:schemaLocation="https://PRIVATE" ')
        rep = parse_mpd(body, BASE).representations[0]
        self.assertEqual(rep.descriptors[0], ('Role', 'urn:mpeg:dash:role:2011', 'main'))
        self.assertEqual(rep.descriptors[1][-1], '2')
        self.assertNotIn('PRIVATE', repr(rep))

    def test_constant_resource_and_overlapping_init_are_rejected(self):
        for replacement in (b'constant.m4s', b'$RepresentationID$/init.mp4'):
            body = mpd().replace(b'$RepresentationID$/$Time$.m4s?SECRET', replacement)
            with self.subTest(replacement=replacement), self.assertRaisesRegex(DASHPlanError, 'duplicate_segment'):
                plan_representation(parse_mpd(body, BASE).representations[0])

    def test_aggregate_url_memory_budget(self):
        rep = parse_mpd(mpd(), BASE).representations[0]
        with patch('drive_downloader.media_dash.MAX_PLAN_URL_BYTES', 100):
            with self.assertRaisesRegex(DASHPlanError, 'dash_plan_url_limit'):
                plan_representation(rep)

    def test_empty_period_or_adaptation_is_not_silently_omitted(self):
        for body in (mpd(''), mpd('<AdaptationSet/>'),
                     mpd().replace(b'<AdaptationSet id="audio"', b'<AdaptationSet/><AdaptationSet id="audio"')):
            with self.subTest(body=body), self.assertRaises(DASHPlanError):
                parse_mpd(body, BASE)

    def test_duplicate_representation_id_across_adaptations(self):
        body = mpd().decode()
        adaptation = body[body.index('<AdaptationSet'):body.index('</AdaptationSet>') + len('</AdaptationSet>')]
        body = body.replace(adaptation, adaptation + adaptation.replace('id="audio"', 'id="audio2"'))
        with self.assertRaisesRegex(DASHPlanError, 'duplicate_or_empty_identity'):
            parse_mpd(body.encode(), BASE)


if __name__ == '__main__':
    unittest.main()
