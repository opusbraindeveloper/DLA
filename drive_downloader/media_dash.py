"""Private finite MPD descriptors and bounded segment addressing.

No URL in this module grants network access. Fetches must use the pinned client.
Descriptors are ephemeral; do not serialize them to the catalog, database or UI.
The execution engine does not yet accept DASH plans.
"""
from dataclasses import dataclass, field
from fractions import Fraction
import hashlib
import re
from urllib.parse import urljoin
import xml.etree.ElementTree as ET

from .http_transport import HTTPPolicyError, validate_url
from .media_dash_timeline import MAX_INTEGER, TimelineEntry, TimelineSegment, expand_timeline
from .media_dash_template import expand_template
from .media_dash_sidx import parse_sidx

NS = '{urn:mpeg:dash:schema:mpd:2011}'
MAX_MPD_BYTES = 2 * 1024 * 1024
MAX_NODES = 30_000
MAX_REPRESENTATIONS = 512
MAX_PLAN_URL_BYTES = 8 * 1024 * 1024


class DASHPlanError(ValueError):
    """Stable diagnostic without source text or URLs."""


@dataclass(frozen=True)
class DASHResource:
    url: str = field(repr=False)
    offset: int | None = None
    length: int | None = None


@dataclass(frozen=True)
class DASHResourceSpec:
    source: str | None = field(default=None, repr=False)
    byte_range: str | None = field(default=None, repr=False)


@dataclass(frozen=True)
class DASHAddressing:
    kind: str
    attributes: tuple[tuple[str, str], ...] = field(repr=False)
    timeline: tuple[TimelineEntry, ...] = ()
    initialization: DASHResourceSpec | None = None
    resources: tuple[DASHResourceSpec, ...] = ()


@dataclass(frozen=True)
class DASHRepresentation:
    # Indices are local to this exact manifest, not durable source identities.
    key: tuple[int, int, int]
    period_id: str | None = field(repr=False)
    adaptation_id: str | None = field(repr=False)
    representation_id: str | None = field(repr=False)
    period_start: Fraction
    period_duration: Fraction
    bandwidth: int
    metadata: tuple[tuple[str, str], ...] = field(repr=False)
    descriptors: tuple[tuple[str, str, str], ...] = field(repr=False)
    base_url: str = field(repr=False)
    addressing: DASHAddressing
    presentation_duration: Fraction | None = None


@dataclass(frozen=True)
class DASHSegment:
    timing: TimelineSegment
    resource: DASHResource
    initialization: DASHResource | None
    starts_with_sap: bool | None = None
    sap_type: int | None = None
    sap_delta_time: int | None = None


@dataclass(frozen=True)
class DASHPlan:
    representation_key: tuple[int, int, int]
    segments: tuple[DASHSegment, ...]
    nominal_timing: bool = False
    index_reference_id: int | None = None
    period_start: Fraction | None = None
    period_duration: Fraction | None = None
    presentation_duration: Fraction | None = None


@dataclass(frozen=True)
class DASHManifest:
    representations: tuple[DASHRepresentation, ...]
    tree_sha256: str


def dash_tree_digest(root):
    """Prefix-independent parser-tree identity, distinct from HTTP body bytes."""
    canonical = ET.canonicalize(ET.tostring(root, encoding='unicode'), rewrite_prefixes=True)
    return hashlib.sha256(canonical.encode('utf-8')).hexdigest()


class _TreeBuilder(ET.TreeBuilder):
    def __init__(self):
        super().__init__()
        self.depth = self.nodes = 0

    def doctype(self, name, pubid, system):
        raise DASHPlanError('dash_xml_dtd_pending')

    def pi(self, target, text):
        raise DASHPlanError('dash_xml_processing_instruction_pending')

    def start(self, tag, attrs):
        self.depth += 1
        self.nodes += 1
        if self.depth > 32 or self.nodes > MAX_NODES or len(attrs) > 64:
            raise DASHPlanError('dash_xml_limit')
        if any(len(value) > 16384 for value in attrs.values()):
            raise DASHPlanError('dash_xml_limit')
        if any(key.startswith('{http://www.w3.org/1999/xlink}') for key in attrs):
            raise DASHPlanError('dash_xlink_pending')
        return super().start(tag, attrs)

    def end(self, tag):
        self.depth -= 1
        return super().end(tag)


def _integer(text, *, minimum=0):
    if not re.fullmatch(r'-?[0-9]{1,19}', text):
        raise DASHPlanError('dash_invalid_integer')
    value = int(text)
    if not minimum <= value <= MAX_INTEGER:
        raise DASHPlanError('dash_invalid_integer')
    return value


def _duration(text):
    # Calendar months/years have no constant duration and cannot be guessed.
    match = re.fullmatch(r'P(?:(\d{1,19})D)?(?:T(?:(\d{1,19})H)?'
                         r'(?:(\d{1,19})M)?(?:(\d{1,19}(?:\.\d{1,9})?)S)?)?', text)
    if not match or not any(match.groups()) or text.endswith('T'):
        raise DASHPlanError('dash_invalid_duration')
    value = sum((Fraction(part or 0) * unit for part, unit in
                 zip(match.groups(), (86400, 3600, 60, 1))), Fraction(0))
    if value.numerator > MAX_INTEGER:
        raise DASHPlanError('dash_invalid_duration')
    return value


def _url(base, value):
    if not isinstance(value, str) or not value or len(value) > 16384 or any(ord(c) <= 32 for c in value):
        raise DASHPlanError('dash_invalid_url')
    try:
        result = validate_url(urljoin(base, value))
        if len(result) > 16384:
            raise DASHPlanError('dash_invalid_url')
        return result
    except (HTTPPolicyError, ValueError):
        raise DASHPlanError('dash_invalid_url') from None


def _children(node, name):
    return list(node.findall(NS + name))


def _check(node, attributes, children):
    if set(node.attrib) - set(attributes) or any(child.tag not in
            {NS + name for name in children} for child in node):
        raise DASHPlanError('dash_feature_pending')
    if node.text and node.text.strip():
        raise DASHPlanError('dash_unexpected_text')
    if any(child.tail and child.tail.strip() for child in node):
        raise DASHPlanError('dash_unexpected_text')


def _base(node, inherited):
    bases = _children(node, 'BaseURL')
    if len(bases) > 1:
        raise DASHPlanError('dash_baseurl_alternatives_pending')
    if not bases:
        return inherited
    base = bases[0]
    if list(base) or set(base.attrib) - {'serviceLocation'}:
        raise DASHPlanError('dash_baseurl_attributes_pending')
    return _url(inherited, (base.text or '').strip())


def _addressing(node, inherited):
    nodes = [child for child in node if child.tag in
             {NS + name for name in ('SegmentTemplate', 'SegmentList', 'SegmentBase')}]
    if len(nodes) > 1:
        raise DASHPlanError('dash_duplicate_addressing')
    if not nodes:
        return inherited
    node = nodes[0]
    kind = node.tag[len(NS):]
    if inherited is None or inherited.kind != kind:
        inherited = DASHAddressing(kind, ())
    allowed_attrs = {'timescale', 'presentationTimeOffset'}
    allowed_children = {'Initialization'}
    if kind == 'SegmentBase':
        allowed_attrs |= {'indexRange', 'indexRangeExact'}
    else:
        allowed_attrs |= {'duration', 'startNumber', 'eptDelta'}
        allowed_children |= {'SegmentTimeline'}
        if kind == 'SegmentTemplate':
            allowed_attrs |= {'media', 'initialization'}
        else:
            allowed_children |= {'SegmentURL'}
    _check(node, allowed_attrs, allowed_children)
    attrs = {**dict(inherited.attributes), **node.attrib}
    timeline = inherited.timeline
    timelines = _children(node, 'SegmentTimeline')
    if len(timelines) > 1:
        raise DASHPlanError('dash_duplicate_timeline')
    if timelines:
        _check(timelines[0], set(), {'S'})
        timeline = []
        for entry in timelines[0]:
            _check(entry, {'t', 'd', 'r'}, set())
            if 'd' not in entry.attrib:
                raise DASHPlanError('dash_missing_duration')
            timeline.append(TimelineEntry(
                _integer(entry.attrib['d'], minimum=1),
                _integer(entry.attrib['t']) if 't' in entry.attrib else None,
                _integer(entry.attrib.get('r', '0'), minimum=-1)))
        timeline = tuple(timeline)
        if not timeline:
            raise DASHPlanError('dash_empty_timeline')
    if timeline and ('duration' in attrs or 'eptDelta' in attrs):
        raise DASHPlanError('dash_conflicting_timing')
    initializations = _children(node, 'Initialization')
    if len(initializations) > 1:
        raise DASHPlanError('dash_duplicate_initialization')
    initialization = inherited.initialization
    if initializations:
        entry = initializations[0]
        _check(entry, {'sourceURL', 'range'}, set())
        initialization = DASHResourceSpec(entry.attrib.get('sourceURL'), entry.attrib.get('range'))
    if initialization and 'initialization' in attrs:
        raise DASHPlanError('dash_conflicting_initialization')
    resources = inherited.resources
    urls = _children(node, 'SegmentURL')
    if urls:
        resources = []
        for entry in urls:
            _check(entry, {'media', 'mediaRange'}, set())
            resources.append(DASHResourceSpec(entry.attrib.get('media'), entry.attrib.get('mediaRange')))
        resources = tuple(resources)
    return DASHAddressing(kind, tuple(sorted(attrs.items())), timeline, initialization, resources)


def _identities(nodes):
    seen = set()
    for node in nodes:
        identity = node.attrib.get('id')
        if identity is not None:
            if not identity or identity in seen:
                raise DASHPlanError('dash_duplicate_or_empty_identity')
            seen.add(identity)


def _period_times(periods, total):
    starts = [_duration(p.attrib['start']) if 'start' in p.attrib else None for p in periods]
    durations = [_duration(p.attrib['duration']) if 'duration' in p.attrib else None
                 for p in periods]
    if starts[0] is None:
        starts[0] = Fraction(0)
    for index in range(len(periods)):
        if starts[index] is None:
            if durations[index - 1] is None:
                raise DASHPlanError('dash_period_timing_ambiguous')
            starts[index] = starts[index - 1] + durations[index - 1]
        if durations[index] is None:
            boundary = starts[index + 1] if index + 1 < len(periods) else total
            if boundary is None:
                raise DASHPlanError('dash_period_timing_unbounded')
            durations[index] = boundary - starts[index]
        finish = starts[index] + durations[index]
        if durations[index] <= 0 or finish > MAX_INTEGER or (total is not None and finish > total):
            raise DASHPlanError('dash_period_timing_invalid')
        if index and starts[index] < starts[index - 1] + durations[index - 1]:
            raise DASHPlanError('dash_period_overlap_pending')
    return tuple(zip(starts, durations))


_METADATA = {'mimeType', 'codecs', 'width', 'height', 'frameRate', 'audioSamplingRate',
             'scanType', 'sar', 'startWithSAP', 'lang', 'contentType', 'par'}
_CHILDREN = {'BaseURL', 'SegmentTemplate', 'SegmentList', 'SegmentBase'}
_DESCRIPTORS = {'Role', 'Accessibility', 'AudioChannelConfiguration'}


def _descriptors(node):
    result = []
    for child in node:
        if child.tag not in {NS + name for name in _DESCRIPTORS}:
            continue
        _check(child, {'schemeIdUri', 'value'}, set())
        if 'schemeIdUri' not in child.attrib:
            raise DASHPlanError('dash_descriptor_scheme_missing')
        result.append((child.tag[len(NS):], child.attrib['schemeIdUri'],
                       child.attrib.get('value', '')))
    return tuple(result)


def parse_mpd_tree(body):
    """Bounded XML parsing shared by provenance capture and semantic planning."""
    if not isinstance(body, bytes) or not body or len(body) > MAX_MPD_BYTES:
        raise DASHPlanError('dash_mpd_limit')
    try:
        text = body.decode('utf-8-sig')
        root = ET.fromstring(text, parser=ET.XMLParser(target=_TreeBuilder()))
    except (UnicodeError, ET.ParseError):
        raise DASHPlanError('dash_invalid_xml') from None
    if root.tag != NS + 'MPD':
        raise DASHPlanError('dash_invalid_root')
    return root


def parse_mpd(body, url):
    """Read static, unencrypted MPDs without fetching anything.

    Unimplemented addressing and extension semantics fail explicitly. Representation
    plans expand on selection, avoiding N representations times N segments in RAM.
    """
    root = parse_mpd_tree(body)
    if any(node.tag == NS + 'ContentProtection' for node in root.iter()):
        raise DASHPlanError('dash_encryption_pending')
    if root.attrib.get('type', 'static') != 'static':
        raise DASHPlanError('dash_live_pending')
    _check(root, {'id', 'type', 'profiles', 'mediaPresentationDuration', 'minBufferTime',
                  'maxSegmentDuration', 'maxSubsegmentDuration',
                  '{http://www.w3.org/2001/XMLSchema-instance}schemaLocation'},
           {'BaseURL', 'Period', 'ProgramInformation', 'ServiceDescription'})
    # Descriptive program text does not affect resource addressing. Never fetch
    # moreInformationURL. Nonempty service extensions still require implementation.
    for program in _children(root, 'ProgramInformation'):
        _check(program, {'lang', 'moreInformationURL'}, {'Title', 'Source', 'Copyright'})
        for child in program:
            if child.attrib or len(child):
                raise DASHPlanError('dash_feature_pending')
    for service in _children(root, 'ServiceDescription'):
        _check(service, {'id'}, set())
    base = _base(root, _url(url, url))
    periods = _children(root, 'Period')
    if not periods or len(periods) > 128:
        raise DASHPlanError('dash_period_count')
    _identities(periods)
    total = _duration(root.attrib['mediaPresentationDuration']) if 'mediaPresentationDuration' in root.attrib else None
    times = _period_times(periods, total)
    representations = []
    for pi, (period, (start, duration)) in enumerate(zip(periods, times)):
        _check(period, {'id', 'start', 'duration'}, _CHILDREN | {'AdaptationSet'})
        period_base = _base(period, base)
        period_addressing = _addressing(period, None)
        adaptations = _children(period, 'AdaptationSet')
        if not adaptations:
            raise DASHPlanError('dash_empty_period')
        _identities(adaptations)
        _identities([rep for adaptation in adaptations
                     for rep in _children(adaptation, 'Representation')])
        for ai, adaptation in enumerate(adaptations):
            _check(adaptation, _METADATA | {'id', 'group', 'segmentAlignment', 'subsegmentAlignment',
                                            'bitstreamSwitching', 'maxWidth', 'maxHeight',
                                            'maxFrameRate', 'minBandwidth', 'maxBandwidth'},
                   _CHILDREN | _DESCRIPTORS | {'Representation'})
            # This is selection metadata. An explicit Representation remains
            # bound to its own AdaptationSet and presentation.
            if ('group' in adaptation.attrib and
                    _integer(adaptation.attrib['group']) > 2**32 - 1):
                raise DASHPlanError('dash_invalid_integer')
            adaptation_base = _base(adaptation, period_base)
            adaptation_addressing = _addressing(adaptation, period_addressing)
            reps = _children(adaptation, 'Representation')
            if not reps:
                raise DASHPlanError('dash_empty_adaptation')
            for ri, rep in enumerate(reps):
                _check(rep, _METADATA | {'id', 'bandwidth', 'qualityRanking'}, _CHILDREN | _DESCRIPTORS)
                if 'bandwidth' not in rep.attrib:
                    raise DASHPlanError('dash_missing_bandwidth')
                addressing = _addressing(rep, adaptation_addressing)
                if addressing is None:
                    raise DASHPlanError('dash_addressing_pending')
                attrs = dict(addressing.attributes)
                if addressing.kind == 'SegmentTemplate' and 'media' not in attrs:
                    raise DASHPlanError('dash_template_media_missing')
                if addressing.kind == 'SegmentList' and not addressing.resources:
                    raise DASHPlanError('dash_empty_segment_list')
                metadata = {key: value for source in (adaptation, rep)
                            for key, value in source.attrib.items() if key in _METADATA}
                representations.append(DASHRepresentation(
                    (pi, ai, ri), period.attrib.get('id'), adaptation.attrib.get('id'),
                    rep.attrib.get('id'), start, duration,
                    _integer(rep.attrib['bandwidth'], minimum=1), tuple(sorted(metadata.items())),
                    _descriptors(adaptation) + _descriptors(rep),
                    _base(rep, adaptation_base), addressing, total))
                if len(representations) > MAX_REPRESENTATIONS:
                    raise DASHPlanError('dash_representation_limit')
    if not representations:
        raise DASHPlanError('dash_no_representations')
    return DASHManifest(tuple(representations), dash_tree_digest(root))


def _resource(base, spec):
    url = base if spec.source is None else _url(base, spec.source)
    if spec.byte_range is None:
        return DASHResource(url)
    match = re.fullmatch(r'([0-9]{1,19})-([0-9]{1,19})', spec.byte_range)
    if not match:
        raise DASHPlanError('dash_invalid_range')
    first, last = map(_integer, match.groups())
    if first > last or last >= MAX_INTEGER:
        raise DASHPlanError('dash_invalid_range')
    return DASHResource(url, first, last - first + 1)


def index_resource(rep: DASHRepresentation) -> DASHResource:
    """Describe the bounded index fetch; the caller still owns transport policy."""
    attrs = dict(rep.addressing.attributes)
    if rep.addressing.kind != 'SegmentBase' or 'indexRange' not in attrs:
        raise DASHPlanError('dash_index_range_missing')
    if attrs.get('indexRangeExact', 'false') not in ('true', 'false', '0', '1'):
        raise DASHPlanError('dash_invalid_index_range_exact')
    resource = _resource(rep.base_url, DASHResourceSpec(byte_range=attrs['indexRange']))
    if resource.length > MAX_MPD_BYTES:
        raise DASHPlanError('dash_index_limit')
    return resource


def _finish_plan(rep, segments, *, nominal=False, index_id=None, index=None):
    result, resources, seen = [], [], set()
    url_bytes = 0
    for segment in segments:
        resource = segment.resource
        if resource in seen:
            raise DASHPlanError('dash_duplicate_segment_resource')
        seen.add(resource)
        url_bytes += len(resource.url.encode('utf-8'))
        if url_bytes > MAX_PLAN_URL_BYTES:
            raise DASHPlanError('dash_plan_url_limit')
        resources.append(resource)
        result.append(segment)
    if not result:
        raise DASHPlanError('dash_no_visible_segments')
    initialization = result[0].initialization
    for resource in (initialization, index):
        if resource:
            url_bytes += len(resource.url.encode('utf-8'))
            if url_bytes > MAX_PLAN_URL_BYTES:
                raise DASHPlanError('dash_plan_url_limit')
            resources.append(resource)
    ranges = {}
    for resource in resources:
        ranges.setdefault(resource.url, []).append((resource.offset or 0,
            resource.offset + resource.length if resource.length is not None else MAX_INTEGER))
    for intervals in ranges.values():
        intervals.sort()
        if any(right[0] < left[1] for left, right in zip(intervals, intervals[1:])):
            raise DASHPlanError('dash_duplicate_segment_resource_or_overlap')
    return DASHPlan(rep.key, tuple(result), nominal, index_id,
                    rep.period_start, rep.period_duration, rep.presentation_duration)


def _indexed_plan(rep, body, index_url=None):
    resource = index_resource(rep)
    if not isinstance(body, bytes) or len(body) != resource.length:
        raise DASHPlanError('dash_index_body_mismatch')
    index = parse_sidx(body, offset=resource.offset)
    source_url = rep.base_url if index_url is None else _url('', index_url)
    resource = DASHResource(source_url, resource.offset, resource.length)
    attrs = dict(rep.addressing.attributes)
    scale = _integer(attrs.get('timescale', '1'), minimum=1)
    # MPD offsets and SIDX samples can have different units. Convert each exactly.
    offset = Fraction(_integer(attrs.get('presentationTimeOffset', '0')), scale)
    initialization = (_resource(rep.base_url, rep.addressing.initialization)
                      if rep.addressing.initialization is not None else None)
    if initialization is not None and initialization.url == rep.base_url:
        initialization = DASHResource(source_url, initialization.offset, initialization.length)
    segments = []
    period_end = rep.period_start + rep.period_duration
    for number, ref in enumerate(index.references, 1):
        begin = rep.period_start + Fraction(ref.sample_time, index.timescale) - offset
        finish = begin + Fraction(ref.duration, index.timescale)
        visible_start = max(rep.period_start, begin)
        visible_end = min(period_end, finish)
        if visible_start >= visible_end:
            continue
        timing = TimelineSegment(number, ref.sample_time, ref.duration, index.timescale,
                                 begin, finish, visible_start, visible_end)
        segments.append(DASHSegment(timing, DASHResource(source_url, ref.offset, ref.length),
            initialization, ref.starts_with_sap, ref.sap_type, ref.sap_delta_time))
    return _finish_plan(rep, segments, index_id=index.reference_id, index=resource)


def plan_representation(rep: DASHRepresentation, *, index_body: bytes | None = None,
                        index_url: str | None = None) -> DASHPlan:
    """Expand this descriptor without inferring identity from an extractor ID.

    Indexed addressing requires the exact body of index_resource(rep). A caller
    must validate HTTP Range and source identity before supplying those bytes.
    """
    addressing = rep.addressing
    if addressing.kind == 'SegmentBase':
        if index_body is None:
            raise DASHPlanError('dash_index_body_required')
        return _indexed_plan(rep, index_body, index_url)
    if index_body is not None or index_url is not None:
        raise DASHPlanError('dash_unexpected_index_body')
    attrs = dict(addressing.attributes)
    scale = _integer(attrs.get('timescale', '1'), minimum=1)
    offset = _integer(attrs.get('presentationTimeOffset', '0'))
    start_number = _integer(attrs.get('startNumber', '1'))
    timeline = addressing.timeline
    nominal = not bool(timeline)
    delta = 0
    if nominal:
        if 'duration' not in attrs:
            raise DASHPlanError('dash_segment_timing_missing')
        duration = _integer(attrs['duration'], minimum=1)
        delta = _integer(attrs.get('eptDelta', '0'), minimum=-MAX_INTEGER)
        if addressing.kind == 'SegmentList':
            # List @duration positions are relative to segment number one.
            # Timeline entries, in contrast, carry their own sample times.
            if start_number == 0:
                raise DASHPlanError('dash_list_start_number')
            start = offset + delta + (start_number - 1) * duration
            repeat = len(addressing.resources) - 1
        else:
            start, repeat = offset + delta, -1
        if not 0 <= start <= MAX_INTEGER:
            raise DASHPlanError('dash_sample_time_bounds')
        timeline = (TimelineEntry(duration, start, repeat),)
    timings = expand_timeline(timeline, timescale=scale,
        presentation_time_offset=offset, start_number=start_number,
        period_start=rep.period_start, period_duration=rep.period_duration,
        include_outside=addressing.kind == 'SegmentList')
    if addressing.kind == 'SegmentList' and len(timings) != len(addressing.resources):
        raise DASHPlanError('dash_list_timeline_count')
    variables = {'representation_id': rep.representation_id, 'bandwidth': rep.bandwidth}
    initialization = None
    if addressing.initialization is not None:
        initialization = _resource(rep.base_url, addressing.initialization)
    elif 'initialization' in attrs:
        initialization = DASHResource(_url(rep.base_url,
            expand_template(attrs['initialization'], **variables)))
    def segments():
        for position, timing in enumerate(timings):
            if timing.visible_start >= timing.visible_end:
                continue
            if addressing.kind == 'SegmentList':
                resource = _resource(rep.base_url, addressing.resources[position])
            else:
                # Simple addressing uses sample time minus eptDelta in $Time$.
                # Its timeline is nominal, never evidence of actual sample bounds.
                resource = DASHResource(_url(rep.base_url, expand_template(attrs['media'],
                    number=timing.number, time=timing.sample_time - delta, **variables)))
            yield DASHSegment(timing, resource, initialization)
    return _finish_plan(rep, segments(), nominal=nominal)
