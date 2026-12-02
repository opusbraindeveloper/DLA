"""Verify an isolated source snapshot against objects in an explicit Git repo.

The supplied repository is the trust root.  This proves equality with its local
objects only; it does not authenticate a remote, signer, author or repository
owner.
"""
import argparse
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import re
import stat
import subprocess


MODES = {'100644', '100755', '120000'}


def _git(repo, *arguments):
    result = subprocess.run(['git', '-C', str(repo), *arguments],
                            check=False, capture_output=True)
    if result.returncode:
        raise ValueError('Git object query failed')
    return result.stdout


def _canonical_commit(repo, revision):
    raw = _git(repo, 'rev-parse', '--verify', revision + '^{commit}').strip()
    commit = raw.decode('ascii', errors='strict')
    if not re.fullmatch(r'[0-9a-f]{40,64}', commit):
        raise ValueError('Git returned an invalid commit identity')
    return commit


def _safe_name(name):
    if not isinstance(name, str) or not name or name == '.' or '\\' in name:
        raise ValueError('Unsafe source path')
    if any(part in ('', '.', '..') for part in name.split('/')):
        raise ValueError('Unsafe source path')
    path = PurePosixPath(name)
    if path.is_absolute():
        raise ValueError('Unsafe source path')
    return path


def _safe_link(name, data):
    try:
        target = data.decode('utf-8', errors='strict')
    except UnicodeDecodeError as error:
        raise ValueError('Symlink target is not UTF-8') from error
    if not target or '\\' in target or PurePosixPath(target).is_absolute():
        raise ValueError('Unsafe source symlink target')
    parts = list(_safe_name(name).parent.parts)
    for part in PurePosixPath(target).parts:
        if part in ('', '.'):
            continue
        if part == '..':
            if not parts:
                raise ValueError('Source symlink escapes snapshot')
            parts.pop()
        else:
            parts.append(part)


def _validate_manifest(document):
    if not isinstance(document, dict) or document.get('schema_version') != 1:
        raise ValueError('Unsupported source manifest schema')
    if set(document) != {'schema_version', 'commit', 'tree', 'files'}:
        raise ValueError('Malformed source manifest')
    if not isinstance(document['commit'], str) or not re.fullmatch(r'[0-9a-f]{40,64}', document['commit']):
        raise ValueError('Invalid source manifest commit')
    if not isinstance(document['tree'], str) or not re.fullmatch(r'[0-9a-f]{40,64}', document['tree']):
        raise ValueError('Invalid source manifest tree')
    seen = set()
    if not isinstance(document['files'], list) or not document['files']:
        raise ValueError('Source manifest has no files')
    for record in document['files']:
        if not isinstance(record, dict) or set(record) != {'path', 'mode', 'bytes', 'sha256'}:
            raise ValueError('Malformed source manifest entry')
        name = record['path']
        _safe_name(name)
        if name in seen:
            raise ValueError('Duplicate source manifest path')
        seen.add(name)
        if record['mode'] not in MODES:
            raise ValueError('Unsupported source manifest mode')
        if not isinstance(record['bytes'], int) or record['bytes'] < 0:
            raise ValueError('Invalid source manifest size')
        if not isinstance(record['sha256'], str) or not re.fullmatch(r'[0-9a-f]{64}', record['sha256']):
            raise ValueError('Invalid source manifest hash')


def create_manifest(repo, revision):
    """Build a deterministic receipt from committed objects, not worktree bytes."""
    repo = Path(repo).resolve(strict=True)
    commit = _canonical_commit(repo, revision)
    tree = _git(repo, 'rev-parse', '--verify', commit + '^{tree}').strip().decode('ascii')
    files = []
    for raw in _git(repo, 'ls-tree', '-r', '-z', commit).split(b'\0'):
        if not raw:
            continue
        header, raw_name = raw.split(b'\t', 1)
        mode, kind, oid = header.decode('ascii').split(' ')
        if kind != 'blob' or mode not in MODES:
            raise ValueError('Unsupported special Git tree entry')
        try:
            name = raw_name.decode('utf-8', errors='strict')
        except UnicodeDecodeError as error:
            raise ValueError('Source path is not UTF-8') from error
        _safe_name(name)
        data = _git(repo, 'cat-file', 'blob', oid)
        if mode == '120000':
            _safe_link(name, data)
        files.append({'path': name, 'mode': mode, 'bytes': len(data),
                      'sha256': hashlib.sha256(data).hexdigest()})
    document = {'schema_version': 1, 'commit': commit, 'tree': tree,
                'files': sorted(files, key=lambda item: item['path'])}
    _validate_manifest(document)
    return document


def _snapshot_entries(snapshot):
    entries = set()
    for root, directories, files in os.walk(snapshot, topdown=True, followlinks=False):
        base = Path(root)
        for name in list(directories):
            path = base / name
            if path.is_symlink():
                directories.remove(name)
                entries.add(path.relative_to(snapshot).as_posix())
        for name in files:
            entries.add((base / name).relative_to(snapshot).as_posix())
    return entries


def verify_snapshot(repo, manifest_path, snapshot, expected_commit):
    """Recompute Git evidence, then verify every snapshot entry exactly."""
    repo = Path(repo).resolve(strict=True)
    manifest_path = Path(manifest_path).resolve(strict=True)
    raw = manifest_path.read_bytes()
    document = json.loads(raw)
    _validate_manifest(document)
    if document['commit'] != expected_commit:
        raise ValueError('Source manifest belongs to a different commit')
    trusted = create_manifest(repo, expected_commit)
    if document != trusted:
        raise ValueError('Source manifest differs from explicit Git trust root')

    snapshot = Path(snapshot).resolve(strict=True)
    expected = {record['path']: record for record in trusted['files']}
    if _snapshot_entries(snapshot) != set(expected):
        raise ValueError('Source snapshot paths differ from manifest')
    for name, record in expected.items():
        target = snapshot.joinpath(*PurePosixPath(name).parts)
        mode = stat.S_IFMT(target.lstat().st_mode)
        if record['mode'] == '120000':
            if mode != stat.S_IFLNK:
                raise ValueError('Source snapshot link mode differs')
            data = os.fsencode(os.readlink(target))
            _safe_link(name, data)
            try:
                resolved = target.resolve(strict=True)
            except (OSError, RuntimeError) as error:
                raise ValueError('Source snapshot symlink is broken or cyclic') from error
            if not resolved.is_relative_to(snapshot):
                raise ValueError('Source snapshot symlink resolves outside snapshot')
        else:
            if mode != stat.S_IFREG:
                raise ValueError('Source snapshot contains a special entry')
            executable = bool(target.stat().st_mode & 0o111)
            if executable != (record['mode'] == '100755'):
                raise ValueError('Source snapshot executable mode differs')
            data = target.read_bytes()
        if len(data) != record['bytes'] or hashlib.sha256(data).hexdigest() != record['sha256']:
            raise ValueError('Source snapshot bytes differ from manifest')
    return {'commit': trusted['commit'], 'tree': trusted['tree'], 'files': len(expected),
            'manifest_sha256': hashlib.sha256(raw).hexdigest(), 'snapshot_exact': True,
            'trust_root_repository': str(repo), 'git_signature_verified': False,
            'trust_limit': 'Equality to local Git objects only; remote, signer and ownership not authenticated'}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    subparsers = parser.add_subparsers(dest='command', required=True)
    create = subparsers.add_parser('create')
    create.add_argument('--repo', type=Path, required=True)
    create.add_argument('--commit', required=True)
    create.add_argument('--output', type=Path, required=True)
    verify = subparsers.add_parser('verify')
    verify.add_argument('--repo', type=Path, required=True)
    verify.add_argument('--manifest', type=Path, required=True)
    verify.add_argument('--snapshot', type=Path, required=True)
    verify.add_argument('--expected-commit', required=True)
    args = parser.parse_args()
    if args.command == 'create':
        if args.output.exists():
            parser.error('Refusing to overwrite an existing manifest')
        document = create_manifest(args.repo, args.commit)
        args.output.write_text(json.dumps(document, indent=2, sort_keys=True) + '\n')
        result = {'commit': document['commit'], 'tree': document['tree'],
                  'files': len(document['files']), 'output': str(args.output.resolve())}
    else:
        result = verify_snapshot(args.repo, args.manifest, args.snapshot, args.expected_commit)
    print(json.dumps(result, indent=2, sort_keys=True))


if __name__ == '__main__':
    main()
