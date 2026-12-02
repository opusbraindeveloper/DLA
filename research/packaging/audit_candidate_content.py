"""Count sensitive-pattern matches in verified candidate archives without extracting files."""
import argparse
from collections import Counter
import hashlib
import json
import lzma
from pathlib import Path
import re
import shutil
import subprocess
import tarfile
from tempfile import SpooledTemporaryFile, TemporaryDirectory
import zipfile
import zlib


BLOCK = 128 * 1024
MAX_MEMBERS = 400_000
MAX_BYTES = 8 * 1024**3
MAX_NESTED_ARCHIVE = 256 * 1024**2
MAX_DEPTH = 4
TAR_SUFFIXES = ('.tar', '.tar.gz', '.tgz', '.tar.xz', '.txz', '.tar.bz2', '.tbz2')
ZIP_SUFFIXES = ('.zip', '.whl', '.jar')
OPAQUE_SUFFIXES = ('.7z', '.rar', '.gz', '.xz', '.bz2', '.zst', '.pdf', '.deb', '.rpm', '.iso', '.img')
FROZEN_EXECUTABLES = {
    'opt/dla-native-poc/dla-native-poc',
    'opt/downloadanything/dla-native-poc',
}


class ContentAudit:
    def __init__(self, prefixes):
        self.prefixes = tuple(sorted(set(prefix.encode() for prefix in prefixes)))
        if not self.prefixes or any(not value.startswith(b'/') or not value.endswith(b'/')
                                    or not 3 <= len(value) <= 4096 for value in self.prefixes):
            raise ValueError('Supply non-root absolute path prefixes ending in a slash')
        self.patterns = {
            'google_api_key_shape': ((b'AIza',), re.compile(rb'(?<![A-Za-z0-9_-])AIza[A-Za-z0-9_-]{35}(?![A-Za-z0-9_-])')),
            'github_token_shape': ((b'ghp_', b'gho_', b'ghu_', b'ghs_', b'ghr_', b'github_pat_'),
                                   re.compile(rb'(?<![A-Za-z0-9_])(?:gh[pousr]_[A-Za-z0-9]{36}|github_pat_[A-Za-z0-9_]{82})(?![A-Za-z0-9_])')),
            'private_key_pem_header': ((b'PRIVATE KEY-----',), re.compile(rb'-----BEGIN (?:[A-Z0-9]+ )?PRIVATE KEY-----')),
        }
        self.overlap = max(256, max(map(len, self.prefixes)))
        self.stats = Counter(regular_members=0, link_members=0, directory_members=0,
                             special_members=0, encrypted_zip_members=0,
                             nested_archives=0, member_bytes_read=0, archives_read=0)
        self.matches = Counter(dict.fromkeys(('configured_path_prefix', *self.patterns), 0))
        self.opaque = Counter()
        self.unreadable = Counter()

    def labels(self, data):
        labels = {name for name, (markers, pattern) in self.patterns.items()
                  if any(marker in data for marker in markers) and pattern.search(data)}
        if any(prefix in data for prefix in self.prefixes):
            labels.add('configured_path_prefix')
        return labels

    def walk_member(self, name, size, stream, depth):
        self.stats['regular_members'] += 1
        self.stats['member_bytes_read'] += size
        if self.stats['regular_members'] > MAX_MEMBERS or self.stats['member_bytes_read'] > MAX_BYTES:
            raise ValueError('Archive audit exceeds the configured member or byte limit')
        labels = self.labels(('/' + name.lstrip('/')).encode('utf-8', 'surrogateescape'))
        suffix = name.lower()
        if suffix.endswith(TAR_SUFFIXES + ZIP_SUFFIXES):
            if size > MAX_NESTED_ARCHIVE or depth >= MAX_DEPTH:
                raise ValueError('Nested archive exceeds the configured audit limits')
            self.stats['nested_archives'] += 1
            with SpooledTemporaryFile(max_size=8 * 1024**2) as nested:
                shutil.copyfileobj(stream, nested, BLOCK)
                nested.seek(0)
                try:
                    if suffix.endswith(ZIP_SUFFIXES):
                        self.zip(nested, depth + 1)
                    else:
                        self.tar(nested, depth + 1)
                except (tarfile.TarError, zipfile.BadZipFile, EOFError, lzma.LZMAError, zlib.error):
                    # Upstream tests can ship intentionally malformed archives.
                    # Check available raw bytes and record the uninspected payload.
                    self.unreadable[Path(suffix).suffix] += 1
                    nested.seek(0)
                    labels |= self.stream_labels(nested)
        else:
            if suffix.endswith(OPAQUE_SUFFIXES):
                self.opaque[Path(suffix).suffix] += 1
            labels |= self.stream_labels(stream)
        self.matches.update(labels)

    def stream_labels(self, stream):
        labels = set()
        tail = b''
        while block := stream.read(BLOCK):
            data = tail + block
            labels |= self.labels(data)
            tail = data[-self.overlap:]
        return labels

    def tar(self, stream, depth=0):
        self.stats['archives_read'] += 1
        with tarfile.open(fileobj=stream, mode='r|*') as archive:
            for member in archive:
                if member.isfile():
                    with archive.extractfile(member) as contents:
                        self.walk_member(member.name, member.size, contents, depth)
                elif member.isdir():
                    self.stats['directory_members'] += 1
                    self.matches.update(self.labels(('/' + member.name.lstrip('/')).encode('utf-8', 'surrogateescape')))
                elif member.issym() or member.islnk():
                    self.stats['link_members'] += 1
                    names = ('/' + member.name.lstrip('/') + '\n' + member.linkname).encode('utf-8', 'surrogateescape')
                    self.matches.update(self.labels(names))
                else:
                    self.stats['special_members'] += 1
                    self.matches.update(self.labels(('/' + member.name.lstrip('/')).encode('utf-8', 'surrogateescape')))

    def zip(self, stream, depth):
        self.stats['archives_read'] += 1
        with zipfile.ZipFile(stream) as archive:
            for member in archive.infolist():
                if member.is_dir():
                    self.stats['directory_members'] += 1
                    self.matches.update(self.labels(('/' + member.filename.lstrip('/')).encode()))
                    continue
                if member.flag_bits & 1:
                    self.stats['encrypted_zip_members'] += 1
                    self.matches.update(self.labels(('/' + member.filename.lstrip('/')).encode()))
                    continue
                with archive.open(member) as contents:
                    self.walk_member(member.filename, member.file_size, contents, depth)

    def report(self):
        return {**self.stats, 'matches_by_pattern': dict(self.matches),
                'opaque_members_by_suffix': dict(self.opaque),
                'unreadable_nested_archives_by_suffix': dict(self.unreadable)}


class FrozenPayloadAudit(ContentAudit):
    frozen = None

    def walk_member(self, name, size, stream, depth):
        if depth or name.removeprefix('./') not in FROZEN_EXECUTABLES:
            return super().walk_member(name, size, stream, depth)
        if self.frozen is not None or size > MAX_NESTED_ARCHIVE:
            raise ValueError('Duplicate or oversized frozen launcher in the Debian payload')
        from PyInstaller.archive.readers import CArchiveReader

        with TemporaryDirectory(prefix='dla-content-audit-') as directory:
            executable = Path(directory) / 'launcher'
            with executable.open('xb') as output:
                shutil.copyfileobj(stream, output, BLOCK)
            with executable.open('rb') as contents:
                super().walk_member(name, size, contents, depth)
            self.frozen = scan_frozen_archive(CArchiveReader(str(executable)), self.prefixes)


def scan_frozen_archive(archive, prefixes):
    audit = ContentAudit([prefix.decode() for prefix in prefixes])
    pyz = archive.open_embedded_archive('PYZ.pyz')
    if len(archive.toc) + len(pyz.toc) > MAX_MEMBERS or not pyz.toc:
        raise ValueError('Unexpected frozen launcher member count')
    namespaces = 0

    def scan(container, name, raw):
        audit.stats['regular_members'] += 1
        audit.stats['member_bytes_read'] += len(raw)
        if len(raw) > MAX_NESTED_ARCHIVE or audit.stats['member_bytes_read'] > MAX_BYTES:
            raise ValueError('Frozen launcher audit exceeds the configured byte limit')
        audit.matches.update(audit.labels((container + '/' + name).encode()) | audit.labels(raw))

    for name, (_, _, size, _, _) in archive.toc.items():
        if name != 'PYZ.pyz':
            if size > MAX_NESTED_ARCHIVE:
                raise ValueError('Oversized CArchive member')
            scan('CArchive', name, archive.extract(name))
    for name in pyz.toc:
        raw = pyz.extract(name, raw=True)
        if raw is None:
            namespaces += 1
            audit.matches.update(audit.labels(name.encode()))
        else:
            scan('PYZ', name, raw)
    return {'carchive_entries_excluding_pyz': len(archive.toc) - 1,
            'pyz_entries': len(pyz.toc), 'namespace_entries': namespaces,
            'decoded_members': audit.stats['regular_members'],
            'decoded_bytes': audit.stats['member_bytes_read'],
            'matches_by_pattern': dict(audit.matches)}


def verify_hash(path, expected):
    with path.open('rb') as stream:
        found = hashlib.file_digest(stream, 'sha256').hexdigest()
    if found != expected:
        raise ValueError('An input differs from the local candidate receipt')


def scan_candidate(root, prefixes, *, scan_frozen=False):
    root = root.resolve(strict=True)
    receipt = json.loads((root / 'candidate-verified.json').read_text())
    source = root / 'source.tar'
    companion = root / receipt['component_source_companion']
    package = root / receipt['package']
    if not all(path.resolve(strict=True).is_relative_to(root) for path in (source, companion, package)):
        raise ValueError('Artifact path escapes the candidate directory')
    sections = {}
    for name, path, field in (
        ('source', source, 'source_tar_sha256'),
        ('component_sources', companion, 'component_sources_sha256'),
    ):
        verify_hash(path, receipt[field])
        audit = ContentAudit(prefixes)
        with path.open('rb') as stream:
            audit.tar(stream)
        sections[name] = audit.report()
    verify_hash(package, receipt['package_sha256'])
    for flag, name in (('--ctrl-tarfile', 'deb_control'), ('--fsys-tarfile', 'deb_payload')):
        audit_type = FrozenPayloadAudit if scan_frozen and name == 'deb_payload' else ContentAudit
        audit = audit_type(prefixes)
        with subprocess.Popen(['dpkg-deb', flag, package], stdout=subprocess.PIPE) as command:
            try:
                audit.tar(command.stdout)
                # Drain zero padding so dpkg can finish even after the final tar member.
                while command.stdout.read(BLOCK):
                    pass
            except BaseException:
                command.kill()
                raise
            if command.wait():
                raise ValueError('Debian archive reader failed')
        sections[name] = audit.report()
        if isinstance(audit, FrozenPayloadAudit):
            if audit.frozen is None:
                raise ValueError('The Debian payload has no frozen launcher to inspect')
            sections['frozen_launcher'] = audit.frozen
    return {'candidate_version': receipt['version'], 'source_commit': receipt['source_commit'],
            'source_tar_sha256': receipt['source_tar_sha256'], 'deb_sha256': receipt['package_sha256'],
            'component_sources_sha256': receipt['component_sources_sha256'],
            'sections': sections, 'detected_values_reported': False, 'publication_clearance': False}


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('candidate', type=Path)
    parser.add_argument('--private-path-prefix', action='append', required=True)
    parser.add_argument('--scan-frozen', action='store_true',
                        help='Inspect the launcher from the verified Debian payload using the build venv')
    args = parser.parse_args()
    print(json.dumps(scan_candidate(args.candidate, args.private_path_prefix, scan_frozen=args.scan_frozen), indent=2))
