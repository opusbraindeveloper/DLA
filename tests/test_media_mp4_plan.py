from dataclasses import replace
from fractions import Fraction as F
import unittest

from drive_downloader.media_mp4 import MovieTiming,TrackTiming,TimingField,Edit
from drive_downloader.media_mp4_plan import plan_window
from drive_downloader.media_merge import MediaMergeError


def field(value,width=4):return TimingField(0,width,value)
def edit(duration,media_time,rate=F(1)):return Edit(field(duration),field(media_time),rate)
def movie(edits=None,scale=15360):
    track=TrackTiming(1,field(4000),field(scale),field(scale*4+1024),
                      (edit(4000,1024),) if edits is None else edits)
    return MovieTiming(field(1000),field(4000),(track,),(),False,0)


class MP4WindowPlanTests(unittest.TestCase):
    def test_nonrepresentable_old_time_is_exact_after_rescale(self):
        result=plan_window(movie(),F(37,100),F(243,100));track=result.tracks[0]
        self.assertEqual(result.duration,2060)
        self.assertEqual((track.timescale,track.scale_factor),(76800,5))
        self.assertEqual(track.edits[0].media_time,33536)
        self.assertEqual(F(track.edits[0].media_time,track.timescale),F(1024,15360)+F(37,100))
        self.assertEqual(track.media_duration,(15360*4+1024)*5)

    def test_already_exact_window_needs_no_rescale(self):
        result=plan_window(movie(),F(2,5),F(12,5))
        self.assertEqual(result.movie_scale_factor,1)
        self.assertEqual(result.tracks[0].scale_factor,1)
        self.assertEqual(result.tracks[0].edits[0].media_time,7168)

    def test_movie_scale_and_media_scale_remain_exact(self):
        result=plan_window(movie(),F(1,7),F(9,7))
        self.assertEqual(result.movie_timescale,7000)
        self.assertEqual(F(result.duration,result.movie_timescale),F(8,7))
        t=result.tracks[0]
        self.assertEqual(F(t.edits[0].media_time,t.timescale),F(1024,15360)+F(1,7))

    def test_empty_edits_and_media_discontinuities_are_preserved(self):
        source=movie((edit(500,-1),edit(1500,1024),edit(500,-1),edit(1500,50000)))
        result=plan_window(source,F(1,4),F(13,4));t=result.tracks[0]
        self.assertEqual([e.duration for e in t.edits],[250,1500,500,750])
        self.assertEqual([e.media_time for e in t.edits],[-1,1024,-1,50000])
        self.assertEqual(t.movie_duration,result.duration)

    def test_rate_and_dwell_preserve_media_mapping(self):
        source=movie((edit(2000,1024,F(1,2)),edit(2000,20000,F(0))))
        result=plan_window(source,F(1,3),F(7,3));t=result.tracks[0]
        self.assertEqual(F(t.edits[0].media_time,t.timescale),F(1024,15360)+F(1,6))
        self.assertEqual(t.edits[1].rate,0)
        self.assertEqual(F(t.edits[1].media_time,t.timescale),F(20000,15360))

    def test_track_without_edits_and_shorter_track(self):
        source=movie(edits=());t=replace(source.tracks[0],movie_duration=field(1000))
        source=replace(source,tracks=(t,))
        result=plan_window(source,F(1,2),F(3,2))
        self.assertEqual(result.tracks[0].movie_duration,500)
        self.assertEqual(F(result.tracks[0].edits[0].media_time,result.tracks[0].timescale),F(1,2))
        self.assertEqual(plan_window(source,2,3).tracks[0].edits,())

    def test_fragmented_outside_and_invalid_inputs_rejected(self):
        for source,start,end in ((replace(movie(),fragmented=True),0,1),(movie(),0,5),
                                  (movie(),True,1),(movie(),0.1,1),(movie(),1,1),
                                  (movie((edit(1,0),)),0,1),
                                  (movie((edit(4000,0,F(-1)),)),0,1)):
            with self.subTest(start=start,end=end),self.assertRaises(MediaMergeError):
                plan_window(source,start,end)

    def test_timescale_and_media_duration_overflow_rejected(self):
        with self.assertRaisesRegex(MediaMergeError,'timescale_limit'):
            plan_window(movie(),F(1,4294967291),1)
        source=movie();t=replace(source.tracks[0],media_duration=field((1<<64)-2,8))
        with self.assertRaisesRegex(MediaMergeError,'timing_overflow'):
            plan_window(replace(source,tracks=(t,)),F(37,100),1)

    def test_piecewise_mapping_at_rational_points(self):
        source=movie((edit(500,-1),edit(1500,1024),edit(500,-1),edit(1500,50000,F(1,2))))
        def original(at):
            cursor=F(0)
            for e in source.tracks[0].edits:
                duration=F(e.duration.value,1000)
                if cursor<=at<cursor+duration:
                    return None if e.media_time.value==-1 else F(e.media_time.value,15360)+(at-cursor)*e.rate
                cursor+=duration
            raise AssertionError('Outside source')
        for numerator in range(1,13):
            start=F(numerator,7);end=start+F(4,3)
            result=plan_window(source,start,end);track=result.tracks[0]
            for n in range(21):
                at=(end-start)*F(n,21);cursor=F(0);found=False
                for e in track.edits:
                    duration=F(e.duration,result.movie_timescale)
                    if cursor<=at<cursor+duration:
                        mapped=None if e.media_time==-1 else F(e.media_time,track.timescale)+(at-cursor)*e.rate
                        self.assertEqual(mapped,original(start+at));found=True;break
                    cursor+=duration
                self.assertTrue(found)
