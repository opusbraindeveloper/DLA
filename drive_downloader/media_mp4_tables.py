"""Bounded pure MP4 timing-table transformations for an exact edit writer.

Payloads exclude box headers. Coded samples, sample counts, offsets, flags and
unrelated header fields are retained. This module does not publish a movie or
certify that every timing-bearing extension in that movie has been handled.
"""
import struct
from fractions import Fraction

from .media_merge import MediaMergeError
from .media_mp4_plan import PlannedEdit

U32=(1<<32)-1
U64=(1<<64)-1
I64=(1<<63)-1
MAX_BYTES=8*1024*1024


def serialize_edit_list(edits,*,minimum_version=0):
    """Encode exact planned edits; promote unsigned duration/signed media time.

    Rates are signed 16.16 values and must be exactly representable. Encoding
    a rate does not certify playback semantics (the planner restricts rates).
    Empty edits (-1), dwell rates (0), zero entries and entry order are retained.
    """
    if (type(edits) is not tuple or len(edits)>10000 or type(minimum_version) is not int
            or minimum_version not in (0,1)):fail()
    version=minimum_version;total=0
    for edit in edits:
        if (type(edit) is not PlannedEdit or type(edit.duration) is not int or
                type(edit.media_time) is not int or type(edit.rate) is not Fraction):fail()
        if not 0<=edit.duration<U64 or not -1<=edit.media_time<=I64:fail('media_mp4_timing_overflow')
        total+=edit.duration
        if total>=U64:fail('media_mp4_timing_overflow')
        rate=edit.rate*65536
        if rate.denominator!=1:fail('media_mp4_edit_rate_inexact')
        checked(rate.numerator,32,True)
        if edit.duration>U32 or edit.media_time>(1<<31)-1:version=1
    data=bytearray(bytes([version])+b'\0'*3+struct.pack('>I',len(edits)))
    for edit in edits:
        data.extend(struct.pack('>Qqi' if version else '>Iii',edit.duration,edit.media_time,int(edit.rate*65536)))
    return bytes(data)


def rewrite_edit_list(payload,edits,*,minimum_version=0):
    """Validate elst layout and replace entries without downgrading v1."""
    version=payload_version(payload)
    if type(minimum_version) is not int or minimum_version not in (0,1):fail()
    if len(payload)<8 or payload[1:4]!=b'\0'*3:fail()
    count=struct.unpack_from('>I',payload,4)[0]
    if count>10000 or len(payload)!=8+count*(20 if version else 12):fail()
    for _,media_time,_ in struct.iter_unpack('>Qqi' if version else '>Iii',memoryview(payload)[8:]):
        if media_time < -1:fail()
    return serialize_edit_list(edits,minimum_version=max(version,minimum_version))


def fail(code='media_mp4_table_invalid'):
    raise MediaMergeError(code)


def payload_version(payload, versions=(0,1)):
    if type(payload) is not bytes or not 4<=len(payload)<=MAX_BYTES:fail()
    version=payload[0]
    if version not in versions:fail('media_mp4_version_unsupported')
    return version


def positive_factor(factor):
    if type(factor) is not int or not 1<=factor<=U32:fail()


def checked(value,bits,signed=False):
    minimum=-(1<<(bits-1)) if signed else 0
    maximum=(1<<(bits-1))-1 if signed else (1<<bits)-1
    if not minimum<=value<=maximum:fail('media_mp4_timing_overflow')
    return value


def rescale_sample_table(kind,payload,factor):
    """Scale stts deltas or ctts offsets, preserving order/counts/version."""
    positive_factor(factor)
    if kind not in (b'stts',b'ctts'):fail()
    version=payload_version(payload,(0,) if kind==b'stts' else (0,1))
    if payload[1:4]!=b'\0'*3 or len(payload)<8:fail()
    count=struct.unpack_from('>I',payload,4)[0]
    if len(payload)!=8+count*8:fail()
    result=bytearray(payload);signed=kind==b'ctts' and version==1
    fmt='>i' if signed else '>I'
    for offset in range(8,len(payload),8):
        samples=struct.unpack_from('>I',payload,offset)[0]
        if not samples:fail()
        value=struct.unpack_from(fmt,payload,offset+4)[0]
        struct.pack_into(fmt,result,offset+4,checked(value*factor,32,signed))
    return bytes(result)


def rescale_composition_shift(payload,factor):
    """Scale all cslg fields; promote v0 signed fields to v1 when needed."""
    positive_factor(factor);version=payload_version(payload)
    width=8 if version else 4
    if payload[1:4]!=b'\0'*3 or len(payload)!=4+5*width:fail()
    values=struct.unpack_from('>5q' if version else '>5i',payload,4)
    scaled=[checked(v*factor,64,True) for v in values]
    output_version=1 if version or any(not -(1<<31)<=v<(1<<31) for v in scaled) else 0
    return bytes([output_version])+payload[1:4]+struct.pack('>5q' if output_version else '>5i',*scaled)


def rewrite_timing_header(kind,payload,*,duration,timescale=None):
    """Rebuild mvhd/mdhd/tkhd, retaining dates/flags/tail and promoting duration."""
    version=payload_version(payload)
    if kind not in (b'mvhd',b'mdhd',b'tkhd'):fail()
    if type(duration) is not int or not 0<=duration<U64:fail('media_mp4_timing_overflow')
    if kind==b'tkhd':
        if timescale is not None:fail()
        minimum=96 if version else 84
    else:
        if type(timescale) is not int or not 1<=timescale<=U32:fail()
        if payload[1:4]!=b'\0'*3:fail()
        minimum=(112 if version else 100) if kind==b'mvhd' else (36 if version else 24)
    if len(payload)!=minimum:fail()
    old_width=8 if version else 4
    created=int.from_bytes(payload[4:4+old_width],'big')
    modified=int.from_bytes(payload[4+old_width:4+2*old_width],'big')
    cursor=4+2*old_width
    middle=payload[cursor:cursor+8] if kind==b'tkhd' else timescale.to_bytes(4,'big')
    cursor+=8 if kind==b'tkhd' else 4
    tail=payload[cursor+old_width:]
    # All-ones duration is reserved as unspecified; promote before reaching it.
    output_version=1 if version or duration>=U32 else 0
    width=8 if output_version else 4
    return (bytes([output_version])+payload[1:4]+created.to_bytes(width,'big')+
            modified.to_bytes(width,'big')+middle+duration.to_bytes(width,'big')+tail)
