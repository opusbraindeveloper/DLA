"""Bounded semantic validation for the supported AAC AudioSpecificConfig.

Only plain AAC-LC with an indexed or explicit sample rate and a declared
channel configuration is approved. Other profiles and extensions reject.
"""
from dataclasses import dataclass
import hashlib
import math
import time

from .media_merge import MediaMergeError
from .media_mp4_esds import ESConfiguration
from .media_process import WorkerError


MAX_AAC_CONFIG_BYTES = 64
SAMPLE_RATES = (96000, 88200, 64000, 48000, 44100, 32000, 24000,
                22050, 16000, 12000, 11025, 8000, 7350)
CHANNELS = {1: 1, 2: 2, 3: 3, 4: 4, 5: 5, 6: 6, 7: 8}


def fail(code='config_invalid'):
    raise MediaMergeError('media_mp4_aac_'+code)


@dataclass(frozen=True)
class AACConfiguration:
    object_type: int
    sample_rate: int
    channel_configuration: int
    channels: int
    frame_samples: int
    sha256: str


@dataclass(frozen=True)
class AACElementaryStream:
    es_id: int
    configuration: AACConfiguration
    max_bitrate: int
    average_bitrate: int
    sha256: str


def inspect_aac_configuration(payload, *, timeout=30, cancel_event=None):
    """Validate the complete supported AAC-LC AudioSpecificConfig grammar."""
    try:
        valid_time = type(timeout) in (int, float) and math.isfinite(timeout) and timeout > 0
    except OverflowError:
        valid_time = False
    if (type(payload) is not bytes or not 2 <= len(payload) <= MAX_AAC_CONFIG_BYTES or
            not valid_time or
            (cancel_event is not None and not callable(getattr(cancel_event, 'is_set', None)))):
        fail('argument_invalid')
    deadline = time.monotonic()+timeout

    def check():
        if cancel_event is not None and cancel_event.is_set():
            raise WorkerError('cancelled')
        if time.monotonic() >= deadline:
            raise WorkerError('timeout')

    position = 0

    def bits(count):
        nonlocal position
        check()
        if position+count > len(payload)*8:
            fail()
        value = 0
        for _ in range(count):
            value = (value << 1) | ((payload[position >> 3] >> (7-(position & 7))) & 1)
            position += 1
        return value

    object_type = bits(5)
    if object_type == 31:
        object_type = 32+bits(6)
    if object_type != 2:
        fail('object_type_unsupported')
    frequency_index = bits(4)
    if frequency_index == 15:
        sample_rate = bits(24)
        if not SAMPLE_RATES[-1] <= sample_rate <= SAMPLE_RATES[0]:
            fail('sample_rate_unsupported')
    elif frequency_index < len(SAMPLE_RATES):
        sample_rate = SAMPLE_RATES[frequency_index]
    else:
        fail('sample_rate_unsupported')
    channel_configuration = bits(4)
    if channel_configuration not in CHANNELS:
        fail('channel_configuration_unsupported')
    if bits(1):
        fail('frame_length_unsupported')
    if bits(1):
        fail('core_coder_dependency_unsupported')
    if bits(1):
        fail('extension_unsupported')
    remaining = len(payload)*8-position
    if remaining >= 17:
        if bits(11) != 0x2b7 or bits(5) != 5:
            fail('extension_unsupported')
        if bits(1):
            fail('sbr_unsupported')
    if len(payload)*8-position > 7:
        fail('extension_unsupported')
    while position < len(payload)*8:
        if bits(1):
            fail('extension_unsupported')
    check()
    return AACConfiguration(object_type, sample_rate, channel_configuration,
                            CHANNELS[channel_configuration], 1024,
                            hashlib.sha256(payload).hexdigest())


def inspect_aac_elementary_stream(payload, framed, *, timeout=30,
                                  cancel_event=None):
    """Bind the supported AudioSpecificConfig to its local ES descriptor."""
    try:
        valid_time = type(timeout) in (int, float) and math.isfinite(timeout) and timeout > 0
    except OverflowError:
        valid_time = False
    if (type(payload) is not bytes or type(framed) is not ESConfiguration or not valid_time or
            (cancel_event is not None and not callable(getattr(cancel_event, 'is_set', None))) or
            hashlib.sha256(payload).hexdigest() != framed.sha256):
        fail('elementary_stream_invalid')
    deadline = time.monotonic()+timeout
    if cancel_event is not None and cancel_event.is_set():
        raise WorkerError('cancelled')
    if ((framed.object_type, framed.stream_type) != (64, 5) or framed.upstream or
            framed.depends_on_es_id is not None or framed.ocr_es_id is not None or
            framed.decoder_specific is None):
        fail('elementary_stream_unsupported')
    start, end = framed.sl_configuration
    if payload[start:end] != b'\x02':
        fail('sl_configuration_unsupported')
    start, end = framed.decoder_specific
    remaining = deadline-time.monotonic()
    if remaining <= 0:
        raise WorkerError('timeout')
    configuration = inspect_aac_configuration(payload[start:end], timeout=remaining,
                                              cancel_event=cancel_event)
    return AACElementaryStream(framed.es_id, configuration, framed.max_bitrate,
                               framed.average_bitrate, framed.sha256)
