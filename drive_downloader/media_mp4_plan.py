"""Exact logical MP4 edit-window planning; never edits or publishes bytes.

Rescaling a media timescale requires rewriting every dependent timestamp table.
The returned factors are requirements for a future writer, not permission to
patch mdhd/elst alone. Codec and player-visible endpoint checks remain separate.
"""
from dataclasses import dataclass
from fractions import Fraction
from math import lcm

from .media_merge import MediaMergeError
from .media_mp4 import MovieTiming, TimingField, TrackTiming, Edit

U32=(1<<32)-1
U64=(1<<64)-1
I64=(1<<63)-1


@dataclass(frozen=True)
class PlannedEdit:
    duration: int  # New movie ticks.
    media_time: int  # New media ticks, or -1 for an empty edit.
    rate: Fraction


@dataclass(frozen=True)
class PlannedTrack:
    track_id: int
    timescale: int
    scale_factor: int
    media_duration: int
    movie_duration: int
    edits: tuple[PlannedEdit, ...]


@dataclass(frozen=True)
class WindowPlan:
    start: Fraction
    end: Fraction
    movie_timescale: int
    movie_scale_factor: int
    duration: int
    tracks: tuple[PlannedTrack, ...]


def fail(code='media_mp4_plan_invalid'):
    raise MediaMergeError(code)


def integer(value, maximum=U64):
    if type(value) is not int or not 0<=value<=maximum:fail()
    return value


def field(value, maximum=U64):
    if not isinstance(value,TimingField) or value.width not in (4,8):fail()
    return integer(value.value,min(maximum,(1<<(value.width*8))-1))


def scale_for(base, values):
    result=base
    for value in values:
        result=lcm(result,value.denominator)
        if result>U32:fail('media_mp4_timescale_limit')
    return result


def ticks(value,scale,maximum=U64):
    exact=value*scale
    if exact.denominator!=1:fail('media_mp4_plan_inexact')
    if not 0<=exact.numerator<=maximum:fail('media_mp4_timing_overflow')
    return exact.numerator


def plan_window(movie, start, end):
    if (not isinstance(movie,MovieTiming) or type(start) not in (int,Fraction)
            or type(end) not in (int,Fraction) or not 0<=start<end):fail()
    if movie.fragmented:fail('media_mp4_fragmented_edit_pending')
    start,end=Fraction(start),Fraction(end)
    if any(abs(v.numerator)>I64 or v.denominator>I64 for v in (start,end)):fail()
    movie_scale=field(movie.timescale,U32)
    if not movie_scale:fail()
    movie_duration=field(movie.duration)
    if end>Fraction(movie_duration,movie_scale):fail('media_mp4_window_outside_movie')
    if not isinstance(movie.tracks,tuple) or not 1<=len(movie.tracks)<=16:fail()
    logical=[];ids=set();durations=[end-start]
    for track in movie.tracks:
        if not isinstance(track,TrackTiming):fail()
        identifier=integer(track.track_id,U32)
        if not identifier or identifier in ids:fail()
        ids.add(identifier)
        media_scale=field(track.timescale,U32)
        if not media_scale:fail()
        media_duration=field(track.media_duration)
        track_duration=field(track.movie_duration)
        if track_duration>movie_duration:fail()
        if not isinstance(track.edits,tuple) or len(track.edits)>10000:fail()
        entries=[]
        if not track.edits:
            entries=[(Fraction(track_duration,movie_scale),Fraction(0),Fraction(1))]
        else:
            total=0
            for edit in track.edits:
                if not isinstance(edit,Edit):fail()
                duration=field(edit.duration);total+=duration
                if not isinstance(edit.media_time,TimingField) or edit.media_time.width not in (4,8):fail()
                mt=edit.media_time.value
                if type(mt) is not int or not -1<=mt<=(1<<(8*edit.media_time.width-1))-1:fail()
                rate=edit.rate
                if (type(rate) is not Fraction or rate<0
                        or (rate*65536).denominator!=1 or rate*65536>(1<<31)-1):
                    fail('media_mp4_edit_rate_unsupported')
                entries.append((Fraction(duration,movie_scale),None if mt==-1 else Fraction(mt,media_scale),rate))
            if total!=track_duration:fail('media_mp4_edit_duration_mismatch')
        cursor=Fraction(0);visible=[]
        for duration,media_time,rate in entries:
            left=max(start,cursor);right=min(end,cursor+duration)
            if left<right:
                offset=None if media_time is None else media_time+(left-cursor)*rate
                visible.append((right-left,offset,rate));durations.append(right-left)
            cursor+=duration
        logical.append((track,media_scale,media_duration,visible))
    new_movie_scale=scale_for(movie_scale,durations)
    tracks=[]
    for track,media_scale,media_duration,entries in logical:
        new_scale=scale_for(media_scale,[offset for _,offset,_ in entries if offset is not None])
        factor=new_scale//media_scale
        if media_duration*factor>U64:fail('media_mp4_timing_overflow')
        edits=tuple(PlannedEdit(ticks(duration,new_movie_scale),
                    -1 if offset is None else ticks(offset,new_scale,I64),rate)
                    for duration,offset,rate in entries)
        tracks.append(PlannedTrack(track.track_id,new_scale,factor,media_duration*factor,
                                   sum(e.duration for e in edits),edits))
    return WindowPlan(start,end,new_movie_scale,new_movie_scale//movie_scale,
                      ticks(end-start,new_movie_scale),tuple(tracks))
