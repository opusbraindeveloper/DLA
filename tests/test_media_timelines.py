from dataclasses import FrozenInstanceError
from decimal import Decimal
import unittest

from drive_downloader.media_hls import HLSPlan, HLSPlanError, HLSResource, HLSSegment
from drive_downloader.media_hls_assembly import split_hls_timelines
from drive_downloader.media_segment_store import SegmentInventory


class SplitHLSTimelinesTests(unittest.TestCase):
    def setUp(self):
        self.init_a = HLSResource('https://media.example/init-a.mp4')
        self.init_b = HLSResource('https://media.example/init-b.mp4')

    def segment(self, sequence, discontinuity=0, initialization=None):
        return HLSSegment(sequence, Decimal('3.5'),
                          HLSResource(f'https://media.example/{sequence}.m4s'),
                          initialization, discontinuity)

    def test_splits_on_discontinuity_or_initialization_change(self):
        plan = HLSPlan(4, (
            self.segment(10, 0, self.init_a),
            self.segment(11, 0, self.init_a),
            self.segment(12, 1, self.init_a),
            self.segment(13, 1, self.init_b),
            self.segment(14, 1, self.init_b),
        ))

        groups = split_hls_timelines(plan)

        self.assertEqual([[s.sequence for s in group.segments] for group in groups],
                         [[10, 11], [12], [13, 14]])
        for group in groups:
            _, order, _ = SegmentInventory._layout(group)
            self.assertEqual(len({row[2] for row in order}), 1)
            self.assertEqual(len({row[4] for row in order}), 1)
            self.assertEqual(group.target_duration, plan.target_duration)

    def test_recurring_initialization_is_not_globally_regrouped(self):
        plan = HLSPlan(4, (self.segment(1, 0, self.init_a),
                           self.segment(2, 0, self.init_b),
                           self.segment(3, 0, self.init_a)))

        groups = split_hls_timelines(plan)

        self.assertEqual([[s.sequence for s in group.segments] for group in groups],
                         [[1], [2], [3]])

    def test_rejects_invalid_plan(self):
        with self.assertRaises(HLSPlanError):
            split_hls_timelines(HLSPlan(4, ()))

    def test_preserves_input_and_original_segment_identities(self):
        segments = (self.segment(1, 0, self.init_a), self.segment(2, 1, self.init_b))
        plan = HLSPlan(4, segments)

        groups = split_hls_timelines(plan)

        self.assertIs(plan.segments, segments)
        self.assertEqual(len(groups), 2)
        self.assertIs(groups[0].segments[0], segments[0])
        self.assertIs(groups[1].segments[0], segments[1])
        with self.assertRaises(FrozenInstanceError):
            plan.target_duration = 5


if __name__ == '__main__':
    unittest.main()
