from fractions import Fraction as F
import unittest

from drive_downloader.media_dash_timeline import (
    DASHTimelineError, MAX_INTEGER, TimelineEntry as S, expand_timeline,
)


class DASHTimelineTests(unittest.TestCase):
    def test_implicit_starts_and_numbering(self):
        segments = expand_timeline([S(3, repeat=1), S(2)], start_number=7,
                                   period_duration=8)
        self.assertEqual([(s.number, s.sample_time, s.duration) for s in segments],
                         [(7, 0, 3), (8, 3, 3), (9, 6, 2)])
        self.assertFalse(any(s.requires_clipping for s in segments))

    def test_exact_offset_and_both_boundary_clips(self):
        segments = expand_timeline([S(4, start=8, repeat=2)], timescale=3,
                                   presentation_time_offset=10, period_start=7,
                                   period_duration=F(7, 3))
        self.assertEqual([s.sample_time for s in segments], [8, 12, 16])
        self.assertEqual(segments[0].presentation_start, F(19, 3))
        self.assertEqual(segments[0].visible_start, 7)
        self.assertEqual(segments[-1].presentation_end, F(31, 3))
        self.assertEqual(segments[-1].visible_end, F(28, 3))
        self.assertTrue(segments[0].requires_clipping)
        self.assertTrue(segments[-1].requires_clipping)

    def test_negative_repeat_to_fractional_period_end(self):
        segments = expand_timeline([S(4, repeat=-1)], timescale=3,
                                   period_duration=F(3, 2))
        self.assertEqual([s.sample_time for s in segments], [0, 4])
        self.assertEqual(segments[-1].visible_end, F(3, 2))

    def test_negative_repeat_to_explicit_start_preserves_overlap(self):
        segments = expand_timeline([S(4, repeat=-1), S(2, start=9)],
                                   period_duration=11)
        self.assertEqual([s.sample_time for s in segments], [0, 4, 8, 9])
        self.assertEqual(segments[2].presentation_end, 12)
        self.assertEqual(segments[3].presentation_start, 9)

    def test_explicit_gap_is_not_collapsed(self):
        segments = expand_timeline([S(2), S(2, start=5)], period_duration=7)
        self.assertEqual(segments[0].visible_end, 2)
        self.assertEqual(segments[1].visible_start, 5)

    def test_invisible_references_still_count_for_numbering(self):
        segments = expand_timeline([S(2, repeat=5)], presentation_time_offset=4,
                                   start_number=10, period_duration=4)
        self.assertEqual([s.number for s in segments], [12, 13])

    def test_repetition_limits_and_overflow(self):
        for entries, kwargs in [
            ([S(1, repeat=10_000)], {}),
            ([S(1, repeat=-1)], {'period_duration': MAX_INTEGER}),
            ([S(2, start=MAX_INTEGER)], {}),
            ([S(1, repeat=1)], {'start_number': MAX_INTEGER}),
            ([S(1, repeat=-1), S(1)], {}),
            ([S(1, start=5, repeat=-1), S(1, start=4)], {}),
            ([S(1, start=20)], {}),
            ([], {}),
        ]:
            with self.subTest(entries=entries, kwargs=kwargs):
                options = {'period_duration': 10, **kwargs}
                with self.assertRaises(DASHTimelineError):
                    expand_timeline(entries, **options)

    def test_exact_budget_boundary(self):
        segments = expand_timeline([S(1, repeat=9999)], period_duration=10_000)
        self.assertEqual(len(segments), 10_000)
        self.assertEqual(segments[-1].number, 10_000)

    def test_invalid_types_and_values(self):
        for entry in [S(True), S(0), S(-1), S(1, start=True),
                      S(1, repeat=-2), S(1, repeat=1.0), 'SECRET']:
            with self.subTest(entry=entry), self.assertRaises(DASHTimelineError) as error:
                expand_timeline([entry], period_duration=10)
            self.assertNotIn('SECRET', str(error.exception))
        for options in [{'timescale': 0}, {'timescale': True},
                        {'presentation_time_offset': -1}, {'start_number': True},
                        {'period_start': 0.1}, {'period_start': -1},
                        {'period_duration': 0}, {'period_duration': True},
                        {'period_duration': F(1, MAX_INTEGER + 1)}]:
            with self.subTest(options=options), self.assertRaises(DASHTimelineError):
                expand_timeline([S(1)], **{'period_duration': 10, **options})


if __name__ == '__main__':
    unittest.main()
