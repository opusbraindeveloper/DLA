"""Observed executable mappings of one owned, still-running Linux process tree.

Call capture before the fixture closes its UI. This is a point-in-time observation,
not a statement about every dependency, dynamically loaded future code, or licences.
Only ancestry stat fields are read for unrelated processes. Never read cmdline/env.
"""
from __future__ import annotations

from collections import defaultdict
import hashlib
import os
from pathlib import Path
import re
import stat
import subprocess

PROC = Path('/proc')
SYSTEM_ROOTS = ('/usr/', '/lib/', '/lib64/', '/bin/', '/sbin/')


def _stat_identity(text):
    # comm may contain spaces and parentheses. Fields after its final ')' start at 3.
    fields = text[text.rindex(')') + 2:].split()
    return int(fields[1]), int(fields[19])  # ppid, starttime (field 22)


def _read_identity(pid):
    return _stat_identity((PROC / str(pid) / 'stat').read_text())


def _descendants(root_pid, identities):
    if root_pid not in identities:
        return set()
    owned = {root_pid}
    while True:
        more = {pid for pid, (ppid, _) in identities.items() if ppid in owned}
        if more <= owned:
            return owned
        owned |= more


def _still_owned(pid, root_pid, identities, read_identity=None):
    read_identity = read_identity or _read_identity
    seen = set()
    while pid not in seen and pid in identities:
        seen.add(pid)
        try:
            if read_identity(pid) != identities[pid]:
                return False
        except (OSError, ValueError, IndexError):
            return False
        if pid == root_pid:
            return True
        pid = identities[pid][0]
    return False


def _mapping(line):
    parts = line.split(None, 5)
    if len(parts) < 6 or 'x' not in parts[1] or not parts[5].startswith('/'):
        return None
    path = re.sub(r'\\([0-7]{3})', lambda m: chr(int(m[1], 8)), parts[5].rstrip('\n'))
    major, minor = (int(value, 16) for value in parts[3].split(':'))
    return {'path': path, 'device': (major, minor), 'inode': int(parts[4]),
            'deleted': path.endswith(' (deleted)')}


def _maps(pid):
    result = []
    for line in (PROC / str(pid) / 'maps').read_text().splitlines():
        item = _mapping(line)
        if item is not None:
            result.append(item)
    return result


def _safe_path(raw, bundle):
    path = Path(raw).resolve(strict=True)
    if path.is_relative_to(bundle):
        return path, path.relative_to(bundle).as_posix(), 'bundled'
    # An external mapping outside distribution paths is counted, never disclosed.
    if str(path).startswith(SYSTEM_ROOTS) and raw.startswith(SYSTEM_ROOTS):
        return path, str(path), 'external'
    raise ValueError('External executable mapping outside safe system paths')


def _file_hash(path, device, inode):
    with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), 'rb') as stream:
        before = os.fstat(stream.fileno())
        if not stat.S_ISREG(before.st_mode):
            raise ValueError('Mapped file is not regular')
        if (os.major(before.st_dev), os.minor(before.st_dev), before.st_ino) != (*device, inode):
            raise ValueError('Mapped file device/inode differs from current file')
        digest = hashlib.sha256()
        for chunk in iter(lambda: stream.read(1024 * 1024), b''):
            digest.update(chunk)
        after = os.fstat(stream.fileno())
        current = path.stat()
        fingerprint = lambda s: (s.st_dev, s.st_ino, s.st_size, s.st_mtime_ns, s.st_ctime_ns)
        if fingerprint(before) != fingerprint(after) or fingerprint(after) != fingerprint(current):
            raise ValueError('Mapped file changed while hashing')
        return digest.hexdigest()


def _query(args):
    result = subprocess.run(['dpkg-query', *args], capture_output=True, text=True,
                            check=False, timeout=30)
    if result.returncode not in (0, 1):
        raise ValueError('Package database query failed')
    return result.stdout


def _owner_paths(path):
    # Debian databases can retain /lib names when the mapped path is /usr/lib.
    paths = {path}
    for prefix in ('lib/', 'lib64/', 'bin/', 'sbin/'):
        if path.startswith('/usr/' + prefix):
            paths.add(path[4:])
        elif path.startswith('/' + prefix):
            paths.add('/usr' + path)
    return paths


def _packages(files, limitations):
    external = {item['path']: item for item in files if item['scope'] == 'external'}
    queries = defaultdict(set)
    for path in external:
        for candidate in _owner_paths(path):
            queries[candidate].add(path)
    owners = defaultdict(set)
    paths = sorted(queries)
    for offset in range(0, len(paths), 150):
        for line in _query(['-S', *paths[offset:offset + 150]]).splitlines():
            if ': ' not in line:
                continue
            packages, path = line.split(': ', 1)
            for original in queries.get(path, ()):
                owners[original].update(packages.split(', '))
    names = sorted(set().union(*owners.values())) if owners else []
    packages = {}
    if names:
        fields = '${binary:Package}\t${Version}\t${source:Package}\t${source:Version}\n'
        for line in _query(['-W', '-f=' + fields, *names]).splitlines():
            values = line.split('\t')
            if len(values) != 4 or not all(values):
                continue
            name, version, source, source_version = values
            # Package-controlled names must never turn into arbitrary paths.
            if not re.fullmatch(r'[a-z0-9][a-z0-9+.-]*(?::[a-z0-9-]+)?', name):
                continue
            document = Path('/usr/share/doc') / name.split(':', 1)[0] / 'copyright'
            item = {'id': name + '@' + version, 'name': name, 'version': version,
                    'source_name': source, 'source_version': source_version,
                    'copyright_path': None, 'copyright_sha256': None, 'files': []}
            try:
                canonical = document.resolve(strict=True)
                if not str(canonical).startswith('/usr/share/doc/'):
                    raise ValueError('Copyright document outside system documentation')
                info = canonical.stat()
                item['copyright_sha256'] = _file_hash(canonical,
                    (os.major(info.st_dev), os.minor(info.st_dev)), info.st_ino)
                item['copyright_path'] = str(document)
            except (OSError, ValueError):
                limitations.append({'reason': 'Package copyright evidence unavailable', 'package': item['id']})
            packages[name] = item
    for path, item in external.items():
        item['packages'] = []
        for owner in sorted(owners[path]):
            if owner in packages:
                package = packages[owner]
                item['packages'].append(package['id'])
                package['files'].append(path)
        if not item['packages']:
            limitations.append({'reason': 'External executable mapping has no package metadata', 'path': path})
    return sorted(packages.values(), key=lambda item: item['id'])


def capture(root_pid, bundle_root):
    """Return portable JSON data; caller must own root_pid and invoke while alive."""
    root_pid = int(root_pid)
    if root_pid <= 0:
        raise ValueError('Root PID must be positive')
    bundle = Path(bundle_root).resolve(strict=True)
    if not bundle.is_dir():
        raise ValueError('Bundle root must be a directory')
    limitations = []
    identities = {}
    # Record root identity first, so reuse during enumeration cannot change owner.
    try:
        root_identity = _read_identity(root_pid)
    except (OSError, ValueError, IndexError):
        root_identity = None
        limitations.append({'reason': 'Root process unavailable', 'pid': root_pid})
    for entry in PROC.iterdir():
        if entry.name.isdigit():
            try:
                identities[int(entry.name)] = _read_identity(int(entry.name))
            except (OSError, ValueError, IndexError):
                # These may be unrelated processes; no claims about their maps.
                continue
    if root_identity is None or identities.get(root_pid) != root_identity:
        identities.pop(root_pid, None)
        limitations.append({'reason': 'Root identity unavailable or changed', 'pid': root_pid})
    processes, records = [], {}
    for pid in sorted(_descendants(root_pid, identities)):
        if not _still_owned(pid, root_pid, identities):
            limitations.append({'reason': 'Process exited, reparented or identity changed', 'pid': pid})
            continue
        try:
            mappings = _maps(pid)
        except (OSError, ValueError):
            limitations.append({'reason': 'Process maps unavailable or permission denied', 'pid': pid})
            continue
        # Do not accept content read across a PID identity/ancestry change.
        if not _still_owned(pid, root_pid, identities):
            limitations.append({'reason': 'Process identity changed while reading maps', 'pid': pid})
            continue
        candidates = []
        for mapping in mappings:
            if mapping['deleted']:
                limitations.append({'reason': 'Deleted executable mapping cannot be verified', 'pid': pid})
                continue
            public = None
            try:
                path, public, scope = _safe_path(mapping['path'], bundle)
                digest = _file_hash(path, mapping['device'], mapping['inode'])
                candidates.append((mapping, public, scope, digest))
            except (OSError, ValueError) as error:
                reason = str(error) if isinstance(error, ValueError) else 'Mapped file unavailable or permission denied'
                item = {'reason': reason, 'pid': pid}
                if public is not None:
                    item['path'] = public
                limitations.append(item)
        try:
            final_maps = _maps(pid)
        except (OSError, ValueError):
            final_maps = []
        if not _still_owned(pid, root_pid, identities):
            limitations.append({'reason': 'Process exited or identity changed during hashing', 'pid': pid})
            continue
        processes.append({'pid': pid, 'ppid': identities[pid][0], 'starttime': identities[pid][1]})
        for mapping, public, scope, digest in candidates:
            if mapping not in final_maps:
                limitations.append({'reason': 'Executable mapping changed during hashing', 'pid': pid, 'path': public})
                continue
            key = (scope, public, mapping['device'], mapping['inode'], digest)
            if key not in records:
                records[key] = {'path': public, 'scope': scope, 'sha256': digest,
                                'device': '%x:%x' % mapping['device'], 'inode': mapping['inode'],
                                'processes': [], 'packages': []}
            if pid not in records[key]['processes']:
                records[key]['processes'].append(pid)
    files = sorted(records.values(), key=lambda item: (item['scope'], item['path'], item['sha256']))
    try:
        packages = _packages(files, limitations)
    except (OSError, ValueError, subprocess.TimeoutExpired):
        packages = []
        limitations.append({'reason': 'System package inventory unavailable or incomplete'})
    # Repeated executable ranges and shared libraries need one limitation each.
    limitations = [dict(items) for items in sorted({tuple(sorted(item.items())) for item in limitations})]
    return {'schema_version': 1, 'scope': 'observed-owned-process-tree-executable-file-mappings',
            'root_pid': root_pid, 'processes': processes, 'files': files, 'packages': packages,
            'counts': {'processes': len(processes), 'files': len(files),
                       'external_files': sum(item['scope'] == 'external' for item in files),
                       'bundled_files': sum(item['scope'] == 'bundled' for item in files),
                       'packages': len(packages)},
            'claims': {'complete_runtime_coverage': False, 'future_flows_certified': False,
                       'license_clearance': False},
            'limitations': limitations,
            'observation_limits': ['Processes and mappings created outside this snapshot may be absent.',
                'Only file-backed executable mappings are inventoried; runtime data and future flows are not covered.',
                'Matching current file identity does not attest historical in-memory page bytes.']}
