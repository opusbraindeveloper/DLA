"""Provider-neutral, versioned download manifests without transfer credentials.

Adapters supply stable, non-secret source IDs. Signed URLs, resource keys,
cookies and other access material belong only in ``transfer_reference``.
``None`` means metadata is unknown; zero sizes and empty collections are known.
Paths use relative POSIX syntax, preserving the source hierarchy.
"""
from dataclasses import dataclass, field
import re
from types import MappingProxyType
from typing import Mapping
import unicodedata


SCHEMA_VERSION = 3
_RESUME_POLICIES = {
    'direct': 'validated-range',
    'hls-assembly': 'verified-segments',
    'paired-assembly': 'verified-tracks',
    'paired-hls-assembly': 'verified-tracks-and-segments',
    'dash-assembly': 'verified-segments',
}


def _text(value, name):
    if not isinstance(value, str) or not value.strip() or any(ord(c) < 32 for c in value):
        raise ValueError(f'{name} must be nonempty text without control characters')


def _path(value):
    _text(value, 'relative_path')
    if ('\\' in value or ':' in value
            or any(part in ('', '.', '..') for part in value.split('/'))):
        raise ValueError('relative_path must be a relative POSIX path without traversal')
    return unicodedata.normalize('NFC', value).casefold()


@dataclass(frozen=True)
class DownloadItem:
    source_id: str
    display_name: str
    relative_path: str
    kind: str = 'file'
    size: int | None = None
    hashes: Mapping[str, str] | None = None
    selected: bool = True
    # Opaque adapter-owned material is intentionally absent from to_dict/repr.
    transfer_reference: object = field(default=None, repr=False, compare=False)
    access_mode: str | None = None
    transfer_mode: str | None = None
    resume_checkpoint_bytes: int | None = None

    def __post_init__(self):
        _text(self.source_id, 'source_id')
        _text(self.display_name, 'display_name')
        _path(self.relative_path)
        if type(self.selected) is not bool:
            raise ValueError('selected must be a boolean')
        if self.kind not in ('file', 'folder'):
            raise ValueError('item kind must be file or folder')
        if self.size is not None and (type(self.size) is not int or self.size < 0):
            raise ValueError('size must be a nonnegative integer or None')
        if self.hashes is not None:
            if not isinstance(self.hashes, Mapping):
                raise ValueError('hashes must be an algorithm-to-hex-digest mapping or None')
            normalized = {}
            for algorithm, digest in self.hashes.items():
                _text(algorithm, 'hash algorithm')
                if not re.fullmatch(r'[a-z0-9_-]+', algorithm):
                    raise ValueError('hash algorithm must use lowercase ASCII identifiers')
                if not isinstance(digest, str) or not re.fullmatch(r'(?:[0-9a-fA-F]{2})+', digest):
                    raise ValueError('hash digest must contain hexadecimal bytes')
                length = {'md5': 32, 'sha1': 40, 'sha256': 64, 'sha512': 128}.get(algorithm)
                if length is not None and len(digest) != length:
                    raise ValueError(f'invalid {algorithm} digest length')
                normalized[algorithm] = digest.lower()
            object.__setattr__(self, 'hashes', MappingProxyType(normalized))
        if self.kind == 'folder' and (self.size is not None or self.hashes is not None):
            raise ValueError('folder items cannot declare file size or hashes')
        if self.access_mode not in (None, 'public', 'public-resource-key', 'link'):
            raise ValueError('invalid item access mode')
        if self.transfer_mode is not None and (self.kind != 'file' or not isinstance(self.transfer_mode, str)
                                               or self.transfer_mode not in _RESUME_POLICIES):
            raise ValueError('invalid file transfer mode')
        checkpoint = self.resume_checkpoint_bytes
        if checkpoint is not None and (self.transfer_mode != 'direct' or type(checkpoint) is not int
                                       or checkpoint <= 0 or self.size is not None and checkpoint >= self.size):
            raise ValueError('invalid Range checkpoint')

    @property
    def source_version(self):
        # A source checksum is shareable. Local receipts and HTTP validators are private.
        if self.hashes:
            for algorithm in ('sha256', 'md5'):
                if algorithm in self.hashes:
                    return algorithm + ':' + self.hashes[algorithm]
        return None

    @property
    def resume_policy(self):
        return _RESUME_POLICIES.get(self.transfer_mode)

    def to_dict(self, *, schema_version=SCHEMA_VERSION):
        """Return public metadata only; transfer references are never exported."""
        result = dict(source_id=self.source_id, display_name=self.display_name,
                      relative_path=self.relative_path, kind=self.kind, size=self.size,
                      hashes=dict(self.hashes) if self.hashes is not None else None, selected=self.selected)
        if schema_version >= 3:
            result.update(source_version=self.source_version, access_mode=self.access_mode,
                          transfer_mode=self.transfer_mode, resume_policy=self.resume_policy,
                          resume_checkpoint_bytes=self.resume_checkpoint_bytes)
        return result

    @classmethod
    def from_dict(cls, data, *, schema_version=SCHEMA_VERSION):
        fields = {'source_id', 'display_name', 'relative_path', 'kind', 'size', 'hashes', 'selected'}
        if schema_version >= 3:
            fields.update(('source_version', 'access_mode', 'transfer_mode', 'resume_policy', 'resume_checkpoint_bytes'))
        if not isinstance(data, dict) or set(data) - fields:
            raise ValueError('unknown item manifest fields')
        values = dict(data)
        version = values.pop('source_version', None)
        resume = values.pop('resume_policy', None)
        item = cls(**values)
        if 'source_version' in data and version != item.source_version:
            raise ValueError('source_version does not match source hashes')
        if 'resume_policy' in data and resume != item.resume_policy:
            raise ValueError('resume_policy does not match transfer_mode')
        return item


@dataclass(frozen=True)
class ExecutionSettings:
    concurrency: int
    priority: int
    existing_files: str = 'preserve'

    def __post_init__(self):
        if type(self.concurrency) is not int or not 1 <= self.concurrency <= 8:
            raise ValueError('invalid execution concurrency')
        if type(self.priority) is not int or not 0 <= self.priority <= 10:
            raise ValueError('invalid execution priority')
        if self.existing_files != 'preserve':
            raise ValueError('invalid existing-file policy')

    def to_dict(self):
        return dict(concurrency=self.concurrency, priority=self.priority, existing_files=self.existing_files)

    @classmethod
    def from_dict(cls, data):
        if not isinstance(data, dict) or set(data) != {'concurrency', 'priority', 'existing_files'}:
            raise ValueError('invalid execution settings')
        return cls(**data)


@dataclass(frozen=True)
class DownloadPlan:
    provider: str
    source_id: str
    source_kind: str
    access_mode: str
    items: tuple[DownloadItem, ...]
    display_name: str | None = None
    warnings: tuple[str, ...] = ()
    schema_version: int = SCHEMA_VERSION
    execution: ExecutionSettings | None = None
    inventory_revision: int | None = None
    index_complete: bool | None = None

    def __post_init__(self):
        if type(self.schema_version) is not int or self.schema_version != SCHEMA_VERSION:
            raise ValueError('unsupported download-plan schema version')
        if self.execution is not None and not isinstance(self.execution, ExecutionSettings):
            raise ValueError('execution must be ExecutionSettings or None')
        if self.inventory_revision is not None and (type(self.inventory_revision) is not int
                                                    or self.inventory_revision < 1):
            raise ValueError('inventory_revision must be a positive integer or None')
        if self.index_complete is not None and type(self.index_complete) is not bool:
            raise ValueError('index_complete must be a boolean or None')
        for name in ('provider', 'source_id', 'source_kind', 'access_mode'):
            _text(getattr(self, name), name)
        if self.display_name is not None:
            _text(self.display_name, 'display_name')
        if not isinstance(self.items, (tuple, list)):
            raise ValueError('items must be a sequence of DownloadItem objects')
        object.__setattr__(self, 'items', tuple(self.items))
        if not isinstance(self.warnings, (tuple, list)):
            raise ValueError('warnings must be a sequence of messages')
        for warning in self.warnings:
            _text(warning, 'warning')
        object.__setattr__(self, 'warnings', tuple(self.warnings))
        paths = {}
        for item in self.items:
            if not isinstance(item, DownloadItem):
                raise ValueError('items must contain DownloadItem objects')
            key = _path(item.relative_path)
            if key in paths:
                raise ValueError(f'duplicate destination path: {item.relative_path}')
            paths[key] = item.kind
        for path in paths:
            parts = path.split('/')
            if any(paths.get('/'.join(parts[:n])) == 'file' for n in range(1, len(parts))):
                raise ValueError(f'file cannot be a parent directory: {path}')

    def to_dict(self, *, schema_version=SCHEMA_VERSION):
        if type(schema_version) is not int or schema_version not in (2, SCHEMA_VERSION):
            raise ValueError('unsupported download-plan export version')
        result = dict(schema_version=schema_version, provider=self.provider,
                      source_id=self.source_id, source_kind=self.source_kind,
                      access_mode=self.access_mode, display_name=self.display_name,
                      items=[item.to_dict(schema_version=schema_version) for item in self.items],
                      warnings=list(self.warnings))
        if schema_version >= 3:
            result.update(execution=self.execution.to_dict() if self.execution else None,
                          inventory_revision=self.inventory_revision, index_complete=self.index_complete)
        elif self.access_mode in ('link', 'public-resource-key'):
            # V2 DLA exports classified all link-based sources as public.
            result['access_mode'] = 'public'
        return result

    @classmethod
    def from_dict(cls, data):
        version = data.get('schema_version') if isinstance(data, dict) else None
        if type(version) is not int or version not in (1, 2, SCHEMA_VERSION):
            raise ValueError('unsupported download-plan schema version')
        fields = {'schema_version', 'provider', 'source_id', 'source_kind',
                  'access_mode', 'display_name', 'items', 'warnings'}
        if version == SCHEMA_VERSION:
            fields.update(('execution', 'inventory_revision', 'index_complete'))
        if set(data) - fields:
            raise ValueError('unknown plan manifest fields')
        if not isinstance(data.get('items'), list):
            raise ValueError('manifest items must be a list')
        values = dict(data)
        values['schema_version'] = SCHEMA_VERSION
        if values.get('execution') is not None:
            values['execution'] = ExecutionSettings.from_dict(values['execution'])
        values['items'] = tuple(DownloadItem.from_dict(item, schema_version=version) for item in data['items'])
        return cls(**values)
