"""Public media format metadata and stable selections, never transfer credentials."""
from dataclasses import dataclass, field
import math
import re


class MediaCatalogError(ValueError):
    def __init__(self, code):
        self.code = code
        super().__init__(code)


def identifier(value):
    if not isinstance(value, str) or not re.fullmatch(r'[A-Za-z0-9_.-]{1,128}', value):
        raise MediaCatalogError('media_identifier_invalid')
    return value


def number(value, *, integer=False):
    if value is None:
        return None
    if (type(value) not in ((int,) if integer else (int, float))
            or value < 0 or value > 2**53 - 1 or not math.isfinite(value)):
        raise MediaCatalogError('media_number_invalid')
    return value


def optional_identifier(value):
    return None if value is None else identifier(value)


@dataclass(frozen=True)
class MediaFormat:
    format_id: str
    extension: str | None
    protocol: str
    width: int | None = None
    height: int | None = None
    fps: float | None = None
    video_codec: str | None = None
    audio_codec: str | None = None
    language: str | None = None
    size: int | None = None
    estimated_size: int | None = None
    drm: bool | None = None

    def __post_init__(self):
        identifier(self.format_id)
        identifier(self.protocol)
        for name in ('extension', 'video_codec', 'audio_codec', 'language'):
            optional_identifier(getattr(self, name))
        for name in ('width', 'height', 'size', 'estimated_size'):
            number(getattr(self, name), integer=True)
        number(self.fps)
        if self.drm is not None and type(self.drm) is not bool:
            raise MediaCatalogError('media_drm_invalid')

    @property
    def delivery(self):
        if self.protocol in ('http', 'https'):
            return 'direct'
        if self.protocol in ('m3u8', 'm3u8_native'):
            return 'hls'
        if self.protocol in ('http_dash_segments', 'dash'):
            return 'dash'
        return 'unsupported'

    @property
    def has_video(self):
        return None if self.video_codec is None else self.video_codec != 'none'

    @property
    def has_audio(self):
        return None if self.audio_codec is None else self.audio_codec != 'none'

    def to_dict(self):
        return {name: getattr(self, name) for name in self.__dataclass_fields__}

    @classmethod
    def from_extractor(cls, row):
        if not isinstance(row, dict):
            raise MediaCatalogError('media_format_invalid')
        # Explicit projection: raw URL, headers, fragments, cookies, manifest,
        # downloader options and arbitrary new backend fields never cross here.
        return cls(format_id=row.get('format_id'), extension=row.get('ext'),
                   protocol=row.get('protocol'), width=row.get('width'), height=row.get('height'),
                   fps=row.get('fps'), video_codec=row.get('vcodec'), audio_codec=row.get('acodec'),
                   language=row.get('language'), size=row.get('filesize'),
                   estimated_size=row.get('filesize_approx'), drm=row.get('has_drm'))


@dataclass(frozen=True)
class MediaItem:
    extractor: str
    media_id: str
    title: str
    formats: tuple[MediaFormat, ...]
    thumbnail: str | None = field(default=None, compare=False, repr=False)

    def __post_init__(self):
        identifier(self.extractor)
        identifier(self.media_id)
        if (not isinstance(self.title, str) or not self.title.strip() or len(self.title) > 1000
                or any(ord(c) < 32 or 127 <= ord(c) <= 159 for c in self.title)):
            raise MediaCatalogError('media_title_invalid')
        if not isinstance(self.formats, (tuple, list)) or not 1 <= len(self.formats) <= 500:
            raise MediaCatalogError('media_formats_invalid')
        object.__setattr__(self, 'formats', tuple(self.formats))
        ids = set()
        for fmt in self.formats:
            if not isinstance(fmt, MediaFormat) or fmt.format_id in ids:
                raise MediaCatalogError('media_formats_invalid')
            ids.add(fmt.format_id)

    def to_dict(self):
        return dict(schema_version=1, extractor=self.extractor, media_id=self.media_id,
                    title=self.title, formats=[fmt.to_dict() for fmt in self.formats])

    @classmethod
    def from_dict(cls, data):
        if (not isinstance(data, dict) or set(data) != {'schema_version', 'extractor', 'media_id', 'title', 'formats'}
                or type(data['schema_version']) is not int or data['schema_version'] != 1
                or not isinstance(data['formats'], list) or not 1 <= len(data['formats']) <= 500):
            raise MediaCatalogError('media_catalog_invalid')
        try:
            return cls(data['extractor'], data['media_id'], data['title'],
                       tuple(MediaFormat(**row) for row in data['formats']))
        except TypeError:
            raise MediaCatalogError('media_catalog_invalid') from None

    @classmethod
    def from_extractor(cls, info):
        if not isinstance(info, dict) or info.get('_type', 'video') != 'video':
            raise MediaCatalogError('media_collection_requires_expansion')
        rows = info.get('formats')
        if not isinstance(rows, list) or not 1 <= len(rows) <= 500:
            raise MediaCatalogError('media_formats_invalid')
        thumbnail = info.get('thumbnail')
        return cls(info.get('extractor_key'), info.get('id'), info.get('title'),
                   tuple(MediaFormat.from_extractor(row) for row in rows),
                   thumbnail if isinstance(thumbnail, str) and len(thumbnail) <= 2048 else None)


@dataclass(frozen=True)
class MediaSelection:
    extractor: str
    media_id: str
    mode: str
    format_ids: tuple[str, ...]

    def __post_init__(self):
        identifier(self.extractor)
        identifier(self.media_id)
        if self.mode not in ('original', 'audio', 'video', 'combined'):
            raise MediaCatalogError('media_selection_invalid')
        if not isinstance(self.format_ids, (tuple, list)) or not 1 <= len(self.format_ids) <= 2:
            raise MediaCatalogError('media_selection_invalid')
        object.__setattr__(self, 'format_ids', tuple(self.format_ids))
        for value in self.format_ids:
            identifier(value)
        if len(set(self.format_ids)) != len(self.format_ids):
            raise MediaCatalogError('media_selection_invalid')

    def resolve(self, item):
        if (self.extractor, self.media_id) != (item.extractor, item.media_id):
            raise MediaCatalogError('media_selection_source_changed')
        available = {fmt.format_id: fmt for fmt in item.formats}
        if any(value not in available for value in self.format_ids):
            raise MediaCatalogError('media_selection_format_unavailable')
        chosen = tuple(available[value] for value in self.format_ids)
        if any(fmt.drm is True for fmt in chosen):
            raise MediaCatalogError('media_drm_unsupported')
        if any(fmt.delivery == 'unsupported' for fmt in chosen):
            raise MediaCatalogError('media_protocol_unsupported')
        tracks = [(fmt.has_video, fmt.has_audio) for fmt in chosen]
        valid = (self.mode == 'original' and len(chosen) == 1
                 or self.mode == 'audio' and tracks == [(False, True)]
                 or self.mode == 'video' and tracks == [(True, False)]
                 or self.mode == 'combined' and (tracks == [(True, True)]
                     or len(tracks) == 2 and (True, False) in tracks and (False, True) in tracks))
        if not valid:
            raise MediaCatalogError('media_selection_tracks_incompatible')
        return chosen

    def to_dict(self):
        return dict(schema_version=1, extractor=self.extractor, media_id=self.media_id,
                    mode=self.mode, format_ids=list(self.format_ids))

    @classmethod
    def from_dict(cls, data):
        if (not isinstance(data, dict) or set(data) != {'schema_version', 'extractor', 'media_id', 'mode', 'format_ids'}
                or type(data['schema_version']) is not int or data['schema_version'] != 1):
            raise MediaCatalogError('media_selection_invalid')
        return cls(data['extractor'], data['media_id'], data['mode'], data['format_ids'])
