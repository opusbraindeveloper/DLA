"""Reconcile a public Drive job and its local bytes with an independent JSONL inventory."""
import argparse
from collections import Counter
from contextlib import closing
import hashlib
import json
import os
from pathlib import Path
import posixpath
import re
import sqlite3
import stat
import sys

from .provider import Provider, ProviderError
from .storage import SafeRoot, safe_name


MIN_CORPUS_FILES = 20_000
MAX_ENTRIES = 200_000
MAX_LINE_BYTES = 32 * 1024
_DRIVE_ID = re.compile(r'[A-Za-z0-9_-]{10,200}')
_DIGEST = re.compile(r'[0-9a-f]{64}')


def _object(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError('Duplicate inventory field')
    return result


def _record(raw):
    if len(raw) > MAX_LINE_BYTES:
        raise ValueError('Inventory record is too large')
    try:
        record = json.loads(raw.decode('utf-8'), object_pairs_hook=_object)
    except (ValueError, RecursionError):
        raise ValueError('Invalid inventory record') from None
    if not isinstance(record, dict):
        raise ValueError('Invalid inventory record')
    return record


def _id(value):
    return isinstance(value, str) and _DRIVE_ID.fullmatch(value) is not None


def _load_inventory(path):
    digest = hashlib.sha256()
    descriptor = os.open(path, os.O_RDONLY | os.O_NONBLOCK)
    with os.fdopen(descriptor, 'rb') as stream:
        original = os.fstat(descriptor)
        if not stat.S_ISREG(original.st_mode):
            raise ValueError('Drive inventory must be a regular file')
        raw = stream.readline(MAX_LINE_BYTES + 1)
        header = _record(raw)
        root_id = header.get('root_id')
        if (set(header) != {'schema_version', 'root_id'} or type(header['schema_version']) is not int
                or header['schema_version'] != 1 or not _id(root_id)):
            raise ValueError('Invalid Drive inventory header')
        digest.update(raw)
        entries = {}
        while raw := stream.readline(MAX_LINE_BYTES + 1):
            if len(entries) == MAX_ENTRIES:
                raise ValueError('Drive inventory exceeds the entry limit')
            entry = _record(raw)
            ident, kind, name = entry.get('id'), entry.get('kind'), entry.get('name')
            fields = {'id', 'parent_id', 'kind', 'name'}
            if kind == 'file':
                fields.update(('size', 'sha256'))
            if (set(entry) != fields or not _id(ident) or ident in entries or ident == root_id
                    or not _id(entry['parent_id']) or kind not in ('folder', 'file', 'unsupported')
                    or not isinstance(name, str) or not name.strip() or '\0' in name
                    or any(0xd800 <= ord(char) <= 0xdfff for char in name)):
                raise ValueError('Invalid or duplicate Drive inventory entry')
            if kind == 'file' and (type(entry['size']) is not int or not 0 <= entry['size'] <= 2**63 - 1
                    or not isinstance(entry['sha256'], str) or not _DIGEST.fullmatch(entry['sha256'])):
                raise ValueError('Each binary file requires an independent size and SHA-256')
            entries[ident] = entry
            digest.update(raw)
        if _identity(original) != _identity(os.fstat(descriptor)):
            raise ValueError('Drive inventory changed during verification')
    verified = {root_id}
    for ident in entries:
        chain = set()
        while ident not in verified:
            entry = entries[ident]
            parent_id = entry['parent_id']
            if ident in chain or (parent_id != root_id and
                                  entries.get(parent_id, {}).get('kind') != 'folder'):
                raise ValueError('Drive inventory is not a tree rooted at the declared folder')
            chain.add(ident)
            ident = parent_id
        verified.update(chain)
    return root_id, entries, digest.hexdigest()


def _snapshot(connection, job_id):
    connection.execute('BEGIN')
    job = connection.execute('SELECT * FROM jobs WHERE id=?', (job_id,)).fetchone()
    if job is None:
        raise ValueError('Drive job was not found')
    folders = connection.execute('SELECT source_id,path,state FROM folders WHERE job_id=? '
                                 'AND seen_revision=? LIMIT ?', (job_id, job['revision'], MAX_ENTRIES + 2)).fetchall()
    files = connection.execute('SELECT source_id,source_parent,source_name,path,state,source_status,'
                               'local_hash,source_sha256,size,bytes,selected FROM files '
                               'WHERE job_id=? AND retired=0 AND seen_revision=? LIMIT ?',
                               (job_id, job['revision'], MAX_ENTRIES + 1)).fetchall()
    connection.commit()
    if len(files) + len(folders) > MAX_ENTRIES + 1:
        raise ValueError('Drive job exceeds the entry limit')
    return job, folders, files


def _mapped_name(relative, entry):
    name = posixpath.basename(relative)
    canonical = safe_name(entry['name'])
    if name == canonical:
        return True
    suffix = hashlib.sha256(entry['id'].encode('ascii')).hexdigest()[:10]
    mapped = canonical + '~' + suffix
    return name == mapped or re.fullmatch(re.escape(mapped) + r'-(?:[2-9]|[1-9][0-9]+)', name) is not None


def _read_file(root, relative, size, expected):
    try:
        with root.parent(relative, create=False) as (parent, name):
            fd = root.open_file(parent, name)
            with os.fdopen(fd, 'rb') as source:
                initial = root.fstat_file(fd)
                if not stat.S_ISREG(initial.st_mode) or initial.st_size != size:
                    return False
                digest = hashlib.sha256()
                remaining = size
                while remaining:
                    data = source.read(min(1024 * 1024, remaining))
                    if not data:
                        return False
                    digest.update(data)
                    remaining -= len(data)
                if digest.hexdigest() != expected or _identity(initial) != _identity(root.fstat_file(fd)):
                    return False
                with root.parent(relative, create=False) as (current_parent, current_name):
                    current = root.stat_file(current_parent, current_name)
                    return _identity(initial) == _identity(current)
    except (ValueError, OSError):
        return False


def _identity(info):
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns


def _directory_exists(root, relative):
    try:
        with root.parent(relative, create=False) as (parent, name):
            return stat.S_ISDIR(root.stat_file(parent, name).st_mode)
    except (ValueError, OSError):
        return False


def reconcile(database, job_id, manifest):
    root_id, expected, inventory_hash = _load_inventory(manifest)
    uri = Path(database).resolve(strict=True).as_uri() + '?mode=ro'
    with closing(sqlite3.connect(uri, uri=True)) as connection:
        connection.row_factory = sqlite3.Row
        initial_version = connection.execute('PRAGMA data_version').fetchone()[0]
        job, folder_rows, file_rows = _snapshot(connection, job_id)
        report = _reconcile_snapshot(root_id, expected, inventory_hash, job, folder_rows, file_rows)
        if connection.execute('PRAGMA data_version').fetchone()[0] != initial_version:
            report['differences']['database_changed_during_verification'] = 1
            report['inventory_and_bytes_reconciled'] = False
        return report


def _reconcile_snapshot(root_id, expected, inventory_hash, job, folder_rows, file_rows):
    try:
        source_id = Provider.parse(job['source'])['id']
    except ProviderError:
        raise ValueError('The saved job is not a public Drive folder') from None
    if source_id != root_id:
        raise ValueError('The inventory belongs to a different Drive root')

    differences = Counter()
    folders = {row['source_id']: row for row in folder_rows}
    if root_id not in folders or folders[root_id]['path'] != '' or folders[root_id]['state'] != 'completed':
        differences['root_not_indexed'] += 1
    files = {row['source_id']: row for row in file_rows}
    if len(file_rows) != len(files):
        differences['duplicate_discovered_file_id'] += len(file_rows) - len(files)
    discovered = (folders.keys() | files.keys()) - {root_id}
    differences['missing_inventory_entries'] = len(expected.keys() - discovered)
    differences['unexpected_inventory_entries'] = len(discovered - expected.keys())
    differences['conflicting_inventory_entries'] = len(folders.keys() & files.keys())
    unique_paths = {row['path'] for row in (*folder_rows, *file_rows)}
    differences['duplicate_local_paths'] = len(folder_rows) + len(file_rows) - len(unique_paths)
    if job['state'] != 'completed' or job['index_complete'] != 1:
        differences['job_not_completed'] += 1

    counts = Counter(entry['kind'] for entry in expected.values())
    bytes_verified = files_verified = 0
    with SafeRoot(job['destination'], (job['device'], job['inode'])) as root:
        for ident, entry in expected.items():
            kind = entry['kind']
            row = (folders if kind == 'folder' else files).get(ident)
            parent = folders.get(entry['parent_id'])
            if row is None:
                if ident in discovered:
                    differences['entry_kind_mismatch'] += 1
                continue
            if parent is None or posixpath.dirname(row['path']) != parent['path'] or not _mapped_name(row['path'], entry):
                differences['hierarchy_or_name_mismatch'] += 1
                continue
            if kind == 'folder':
                if row['state'] != 'completed' or not _directory_exists(root, row['path']):
                    differences['folder_not_verified'] += 1
                continue
            if row['source_parent'] != entry['parent_id'] or row['source_name'] != entry['name']:
                differences['hierarchy_or_name_mismatch'] += 1
                continue
            if kind == 'unsupported':
                if row['source_status'] != 'unsupported' or row['state'] != 'skipped':
                    differences['unexpected_unsupported_state'] += 1
                continue
            if row['state'] != 'completed' or row['source_status'] in ('unsupported', 'missing') or row['selected'] != 1:
                differences['expected_file_not_completed'] += 1
                continue
            if (row['bytes'] != entry['size'] or row['local_hash'] != entry['sha256']
                    or row['size'] not in (None, entry['size'])
                    or row['source_sha256'] not in (None, entry['sha256'])):
                differences['saved_receipt_mismatch'] += 1
            if _read_file(root, row['path'], entry['size'], entry['sha256']):
                files_verified += 1
                bytes_verified += entry['size']
            else:
                differences['disk_size_or_sha256_mismatch'] += 1
        root.check()

    differences = {category: count for category, count in sorted(differences.items()) if count}
    return {'inventory_sha256': inventory_hash, 'expected_entries': len(expected),
            'expected_folders': counts['folder'], 'expected_binary_files': counts['file'],
            'expected_unsupported_entries': counts['unsupported'], 'discovered_entries': len(discovered),
            'saved_file_states': dict(sorted(Counter(row['state'] for row in file_rows).items())),
            'binary_files_verified': files_verified, 'bytes_verified': bytes_verified,
            'meets_binary_count': counts['file'] >= MIN_CORPUS_FILES,
            'has_nested_binary': any(entry['kind'] == 'file' and entry['parent_id'] != root_id
                                     for entry in expected.values()),
            'inventory_and_bytes_reconciled': not differences, 'differences': differences}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--database', type=Path, required=True)
    parser.add_argument('--job', required=True)
    parser.add_argument('--expected', type=Path, required=True)
    args = parser.parse_args(argv)
    try:
        report = reconcile(args.database, args.job, args.expected)
    except ValueError as error:
        parser.exit(2, f'{error}\n')
    except (OSError, sqlite3.Error):
        parser.exit(2, 'Could not read the inventory, job database or download destination\n')
    print(json.dumps(report, indent=2, sort_keys=True))
    return 0 if (report['inventory_and_bytes_reconciled'] and report['meets_binary_count']
                 and report['has_nested_binary']) else 1


if __name__ == '__main__':
    raise SystemExit(main())
