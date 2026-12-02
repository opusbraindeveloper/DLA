"""Bounded H.264 SPS/PPS validation for the supported MP4 subset."""
from dataclasses import dataclass
import hashlib
import math
import time

from .media_merge import MediaMergeError
from .media_mp4_avc import inspect_avc_configuration
from .media_process import WorkerError


HIGH_PROFILES = {44, 83, 86, 100, 110, 118, 122, 128, 134, 135, 138, 139, 244}
MAX_PARAMETER_SET_BYTES = 65535


def fail(code='parameter_set_invalid'):
    raise MediaMergeError('media_mp4_h264_'+code)


@dataclass(frozen=True)
class SequenceParameterSet:
    identifier: int
    profile: int
    compatibility: int
    level: int
    chroma_format: int
    luma_depth: int
    chroma_depth: int
    width: int
    height: int
    max_reference_frames: int
    sha256: str


@dataclass(frozen=True)
class PictureParameterSet:
    identifier: int
    sequence_identifier: int
    entropy_coding: bool
    transform_8x8: bool
    sha256: str


@dataclass(frozen=True)
class AVCParameterSets:
    nal_length_bytes: int
    sequence_parameters: tuple[SequenceParameterSet, ...]
    picture_parameters: tuple[PictureParameterSet, ...]
    sha256: str


class _Bits:
    def __init__(self, data, check):
        self.data = data
        self.position = 0
        self.check = check

    def read(self, count):
        self.check()
        if not 0 <= count <= 32 or self.position+count > len(self.data)*8:
            fail()
        value = 0
        for _ in range(count):
            value = (value << 1) | ((self.data[self.position >> 3] >>
                                    (7-(self.position & 7))) & 1)
            self.position += 1
        return value

    def ue(self, maximum=(1 << 31)-1):
        zeros = 0
        while not self.read(1):
            zeros += 1
            if zeros > 31:
                fail()
        value = (1 << zeros)-1+(self.read(zeros) if zeros else 0)
        if value > maximum:
            fail()
        return value

    def se(self, minimum=-(1 << 31), maximum=(1 << 31)-1):
        code = self.ue()
        value = (code+1)//2 if code & 1 else -(code//2)
        if not minimum <= value <= maximum:
            fail()
        return value

    def more_data(self):
        remaining = len(self.data)*8-self.position
        if not remaining:
            fail()
        if ((self.data[self.position >> 3] >> (7-(self.position & 7))) & 1) == 0:
            return True
        return any((self.data[index >> 3] >> (7-(index & 7))) & 1
                   for index in range(self.position+1, len(self.data)*8))

    def finish(self):
        if self.read(1) != 1:
            fail()
        while self.position < len(self.data)*8:
            if self.read(1):
                fail()


def _rbsp(nal, kind, check):
    if (type(nal) is not bytes or not 2 <= len(nal) <= MAX_PARAMETER_SET_BYTES or
            nal[0] & 0x80 or not nal[0] & 0x60 or nal[0] & 31 != kind):
        fail()
    result = bytearray()
    zeros = 0
    for index, value in enumerate(nal[1:]):
        check()
        if zeros >= 2:
            if value == 3:
                if index+2 >= len(nal) or nal[index+2] > 3:
                    fail('emulation_prevention_invalid')
                zeros = 0
                continue
            if value <= 2:
                fail('emulation_prevention_missing')
        result.append(value)
        zeros = zeros+1 if value == 0 else 0
    if not result:
        fail()
    return bytes(result)


def _hrd(bits):
    count = bits.ue(31)+1
    bits.read(4); bits.read(4)
    for _ in range(count):
        bits.ue(); bits.ue(); bits.read(1)
    bits.read(5); bits.read(5); bits.read(5); bits.read(5)


def _vui(bits):
    if bits.read(1):
        aspect = bits.read(8)
        if aspect == 255 and (not bits.read(16) or not bits.read(16)):
            fail()
    if bits.read(1):
        bits.read(1)
    if bits.read(1):
        bits.read(3); bits.read(1)
        if bits.read(1):
            bits.read(8); bits.read(8); bits.read(8)
    if bits.read(1):
        bits.ue(5); bits.ue(5)
    if bits.read(1):
        if not bits.read(32) or not bits.read(32):
            fail()
        bits.read(1)
    nal_hrd = bits.read(1)
    if nal_hrd:
        _hrd(bits)
    vcl_hrd = bits.read(1)
    if vcl_hrd:
        _hrd(bits)
    if nal_hrd or vcl_hrd:
        bits.read(1)
    bits.read(1)
    if bits.read(1):
        bits.read(1)
        bits.ue(16); bits.ue(16); bits.ue(16); bits.ue(16)
        reorder = bits.ue(16)
        buffering = bits.ue(16)
        if reorder > buffering:
            fail()


def _sequence(nal, check):
    data = _rbsp(nal, 7, check); bits = _Bits(data, check)
    profile = bits.read(8); compatibility = bits.read(8)
    if compatibility & 3:
        fail('reserved_bits_invalid')
    level = bits.read(8); identifier = bits.ue(31)
    chroma = 1; luma_depth = chroma_depth = 8
    if profile in HIGH_PROFILES:
        chroma = bits.ue(3)
        if chroma == 3 and bits.read(1):
            fail('separate_colour_plane_unsupported')
        luma_depth = 8+bits.ue(6); chroma_depth = 8+bits.ue(6)
        if luma_depth != 8 or chroma_depth != 8 or bits.read(1):
            fail('bit_depth_unsupported')
        if bits.read(1):
            fail('scaling_matrix_unsupported')
    elif profile not in (66, 77, 88):
        fail('profile_unsupported')
    bits.ue(12)
    order = bits.ue(2)
    if order == 0:
        bits.ue(12)
    elif order == 1:
        bits.read(1); bits.se(); bits.se()
        for _ in range(bits.ue(255)):
            bits.se()
    references = bits.ue(16)
    if bits.read(1):
        fail('frame_number_gaps_unsupported')
    width_mbs = bits.ue(1023)+1; height_map_units = bits.ue(1023)+1
    frame_only = bits.read(1)
    if not frame_only:
        bits.read(1)
    bits.read(1)
    crop = (0, 0, 0, 0)
    if bits.read(1):
        crop = tuple(bits.ue(65535) for _ in range(4))
    if bits.read(1):
        _vui(bits)
    bits.finish()
    sub_width = 1 if chroma in (0, 3) else 2
    sub_height = 2 if chroma == 1 else 1
    crop_x = sub_width
    crop_y = sub_height*(2-frame_only)
    width = width_mbs*16-(crop[0]+crop[1])*crop_x
    height = height_map_units*16*(2-frame_only)-(crop[2]+crop[3])*crop_y
    if not 1 <= width <= 16384 or not 1 <= height <= 16384:
        fail('dimensions_unsupported')
    return SequenceParameterSet(identifier, profile, compatibility, level, chroma,
        luma_depth, chroma_depth, width, height, references,
        hashlib.sha256(nal).hexdigest())


def _picture(nal, check):
    data = _rbsp(nal, 8, check); bits = _Bits(data, check)
    identifier = bits.ue(255); sequence = bits.ue(31)
    entropy = bool(bits.read(1)); bits.read(1)
    if bits.ue(7):
        fail('slice_groups_unsupported')
    bits.ue(31); bits.ue(31); bits.read(1)
    if bits.read(2) > 2:
        fail()
    bits.se(-26, 25); bits.se(-26, 25); bits.se(-12, 12)
    bits.read(1); bits.read(1)
    if bits.read(1):
        fail('redundant_pictures_unsupported')
    transform = False
    if bits.more_data():
        transform = bool(bits.read(1))
        if bits.read(1):
            fail('scaling_matrix_unsupported')
        bits.se(-12, 12)
    bits.finish()
    return PictureParameterSet(identifier, sequence, entropy, transform,
                               hashlib.sha256(nal).hexdigest())


def inspect_avc_parameter_sets(payload, *, timeout=30, cancel_event=None):
    """Validate SPS/PPS syntax, IDs, dependencies and avcC agreement."""
    try:
        valid_time = type(timeout) in (int, float) and math.isfinite(timeout) and timeout > 0
    except OverflowError:
        valid_time = False
    if (type(payload) is not bytes or not valid_time or
            (cancel_event is not None and not callable(getattr(cancel_event, 'is_set', None)))):
        fail('argument_invalid')
    deadline = time.monotonic()+timeout

    def check():
        if cancel_event is not None and cancel_event.is_set():
            raise WorkerError('cancelled')
        if time.monotonic() >= deadline:
            raise WorkerError('timeout')

    check()
    framed = inspect_avc_configuration(payload)
    check()
    if (not framed.sequence_parameters or not framed.picture_parameters or
            framed.sequence_extensions):
        fail('configuration_unsupported')
    sequences = tuple(_sequence(payload[start:end], check)
                      for start, end in framed.sequence_parameters)
    pictures = tuple(_picture(payload[start:end], check)
                     for start, end in framed.picture_parameters)
    sequence_ids = {item.identifier for item in sequences}
    picture_ids = {item.identifier for item in pictures}
    if len(sequence_ids) != len(sequences) or len(picture_ids) != len(pictures):
        fail('duplicate_identifier')
    if any(item.sequence_identifier not in sequence_ids for item in pictures):
        fail('dependency_missing')
    if any((item.profile, item.compatibility, item.level) !=
           (framed.profile, framed.compatibility, framed.level) for item in sequences):
        fail('configuration_mismatch')
    if framed.chroma_format is not None and any(
            (item.chroma_format, item.luma_depth, item.chroma_depth) !=
            (framed.chroma_format, framed.luma_depth, framed.chroma_depth)
            for item in sequences):
        fail('configuration_mismatch')
    check()
    return AVCParameterSets(framed.nal_length_bytes, sequences, pictures,
                            hashlib.sha256(payload).hexdigest())
