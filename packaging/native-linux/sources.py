#!/usr/bin/env python3
"""Authenticate exact inventory source archives using private Ubuntu APT lists.

Offline: no download, extraction, installation, or input changes. Trust starts
at the supplied Ubuntu archive keyring. DSC uploader signatures, freshness,
build reproducibility, copyright and redistribution clearance are not asserted.
"""
import argparse
import gzip
import hashlib
import io
import json
import lzma
from pathlib import Path
import re
import subprocess
from urllib.parse import quote

from inventory_binding import binding


REPOSITORIES = {
    'archive.ubuntu.com_ubuntu_dists_': 'https://archive.ubuntu.com/ubuntu/',
    'security.ubuntu.com_ubuntu_dists_': 'https://security.ubuntu.com/ubuntu/',
    'ports.ubuntu.com_ubuntu-ports_dists_': 'https://ports.ubuntu.com/ubuntu-ports/',
    'old-releases.ubuntu.com_ubuntu_dists_': 'https://old-releases.ubuntu.com/ubuntu/',
}


def require(condition, message):
    if not condition:
        raise ValueError(message)


def safe_input(path, directory=False):
    path = Path(path).absolute()
    require(not any(part.is_symlink() for part in (path, *path.parents)),
            'Symlink input or ancestor: ' + path.name)
    require(path.is_dir() if directory else path.is_file(), 'Missing input: ' + path.name)
    return path


def digest(path):
    path = safe_input(path)
    hasher, size = hashlib.sha256(), 0
    with path.open('rb') as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b''):
            hasher.update(block)
            size += len(block)
    return hasher.hexdigest(), size


def paragraphs(lines):
    record, key = {}, None
    for raw in lines:
        line = raw.rstrip('\r\n')
        if not line:
            if record:
                yield record
            record, key = {}, None
        elif line[0].isspace():
            require(key is not None, 'Orphan control continuation')
            record[key] += '\n' + line[1:]
        else:
            key, sep, value = line.partition(':')
            require(sep and re.fullmatch(r'[A-Za-z0-9-]+', key) and key not in record,
                    'Invalid or duplicate control field')
            record[key] = value.lstrip()
    if record:
        yield record


def safe_path(value, basename=False):
    require(isinstance(value, str) and bool(value), 'Unsafe archive path')
    parts = value.split('/')
    pattern = r'[A-Za-z0-9][A-Za-z0-9+._~:-]*' if basename else r'[A-Za-z0-9][A-Za-z0-9+._~:@-]*'
    require(not value.startswith('/') and all(re.fullmatch(pattern, p)
                and p not in ('.', '..') for p in parts), 'Unsafe archive path')
    require(not basename or len(parts) == 1, 'Unsafe archive basename')
    return value


def checksums(value, basenames=False):
    result = {}
    for line in value.splitlines():
        if not line.strip():
            continue
        fields = line.split()
        require(len(fields) == 3, 'Invalid SHA256 record')
        sha, size, name = fields
        require(re.fullmatch(r'[0-9a-f]{64}', sha) and re.fullmatch(r'[0-9]+', size),
                'Invalid SHA256 or size')
        safe_path(name, basename=basenames)
        require(name not in result, 'Duplicate checksum name')
        result[name] = (sha, int(size))
    require(bool(result), 'Empty SHA256 list')
    return result


def one_record(text):
    records = list(paragraphs(io.StringIO(text)))
    require(len(records) == 1, 'Expected one control record')
    return records[0]


def dsc_record(text):
    # The complete DSC is already authenticated by signed Sources; remove only
    # cleartext-signature framing, without trusting its uploader signature.
    if text.startswith('-----BEGIN PGP SIGNED MESSAGE-----'):
        normalized = text.replace('\r\n', '\n')
        require('\n\n' in normalized and '\n-----BEGIN PGP SIGNATURE-----' in normalized,
                'Malformed signed DSC')
        body = normalized.split('\n\n', 1)[1].split('\n-----BEGIN PGP SIGNATURE-----', 1)[0]
        text = '\n'.join(line[2:] if line.startswith('- ') else line for line in body.splitlines())
    return one_record(text)


def verify(inventory_path, lists_dir, archives_dir,
           keyring=Path('/usr/share/keyrings/ubuntu-archive-keyring.gpg')):
    inventory_path = safe_input(inventory_path)
    lists_dir, archives_dir = safe_input(lists_dir, True), safe_input(archives_dir, True)
    keyring = safe_input(keyring)
    inventory_raw = inventory_path.read_bytes()
    inventory = json.loads(inventory_raw)
    require(inventory.get('schema_version') == 1, 'Unsupported inventory schema')
    required = set()
    require(isinstance(inventory.get('native_packages'), list), 'Missing native package inventory')
    for package in inventory['native_packages']:
        name, version = package.get('source_name'), package.get('source_version')
        require(isinstance(name, str) and re.fullmatch(r'[a-z0-9][a-z0-9+.-]+', name),
                'Missing or invalid source_name')
        require(isinstance(version, str) and re.fullmatch(r'[0-9][A-Za-z0-9.+:~\-]*', version),
                'Missing or invalid source_version')
        required.add((name, version))
    require(bool(required), 'No source packages in inventory')
    result = {'schema_version': 1, 'status': 'verified',
              **binding(inventory_raw, inventory),
              'trust_anchor': {'name': keyring.name, 'sha256': digest(keyring)[0]},
              'releases': [], 'indexes': [], 'sources': [],
              'claims': {'source_archive_integrity': 'signed Ubuntu Sources and DSC SHA256',
                         'license_clearance': False, 'freshness_checked': False,
                         'dsc_uploader_signature_checked': False,
                         'keyring_provenance': 'supplied local trust anchor; not independently authenticated'}}
    candidates = {identity: [] for identity in required}
    seen_indexes = set()
    releases = sorted(lists_dir.glob('*_InRelease'))
    require(bool(releases), 'No InRelease inputs')
    for release in releases:
        safe_input(release)
        prefixes = [prefix for prefix in REPOSITORIES if release.name.startswith(prefix)]
        require(len(prefixes) == 1, 'Unsupported Ubuntu repository: ' + release.name)
        prefix = prefixes[0]
        suite = release.name[len(prefix):-len('_InRelease')]
        require(re.fullmatch(r'[a-z0-9][a-z0-9-]*', suite), 'Invalid release suite')
        process = subprocess.run(['gpgv', '--status-fd', '2', '--output', '-', '--keyring',
                                  str(keyring), str(release)], capture_output=True, check=False)
        signatures = re.findall(r'^\[GNUPG:\] VALIDSIG ([A-F0-9]+) ',
                                process.stderr.decode('utf-8', 'replace'), re.M)
        require(process.returncode == 0 and bool(signatures), 'gpgv failed: ' + release.name)
        fields = one_record(process.stdout.decode('utf-8'))
        require(fields.get('Origin') == 'Ubuntu' and fields.get('Suite') == suite,
                'Unexpected release identity')
        release_hashes = checksums(fields.get('SHA256', ''))
        result['releases'].append({'name': release.name, 'sha256': digest(release)[0],
                                   'suite': suite, 'signers': sorted(set(signatures))})
        for index in sorted(lists_dir.glob(prefix + suite + '_*')):
            suffix = next((suffix for suffix in ('_Sources', '_Sources.gz', '_Sources.xz')
                           if index.name.endswith(suffix)), None)
            if suffix is None:
                continue
            relative = index.name[len(prefix + suite + '_'):].replace('_', '/')
            safe_path(relative)
            require(relative in release_hashes, 'Index absent from signed SHA256: ' + index.name)
            got = digest(index)
            require(got == release_hashes[relative], 'Index SHA256/size mismatch: ' + index.name)
            seen_indexes.add(index.name)
            result['indexes'].append({'name': index.name, 'release': release.name,
                                      'release_path': relative, 'sha256': got[0], 'bytes': got[1]})
            opener = gzip.open if suffix.endswith('.gz') else lzma.open if suffix.endswith('.xz') else open
            with opener(index, 'rt', encoding='utf-8') as stream:
                for record in paragraphs(stream):
                    identity = (record.get('Package'), record.get('Version'))
                    if identity not in candidates:
                        continue
                    directory = safe_path(record.get('Directory', ''))
                    require(directory.startswith('pool/'), 'Source Directory outside pool')
                    hashes = checksums(record.get('Checksums-Sha256', ''), basenames=True)
                    candidates[identity].append((directory, hashes, index.name, REPOSITORIES[prefix]))
    all_indexes = {path.name for path in lists_dir.iterdir()
                   if path.name.endswith(('_Sources', '_Sources.gz', '_Sources.xz'))}
    require(seen_indexes == all_indexes and bool(seen_indexes), 'Unauthenticated source index')
    expected_archives = {}
    for (name, version), matches in sorted(candidates.items()):
        require(bool(matches), 'No authenticated exact source record: ' + name + '@' + version)
        directory, hashes, _, _ = matches[0]
        require(all(other_directory == directory and other_hashes == hashes
                    for other_directory, other_hashes, _, _ in matches),
                'Conflicting source records: ' + name + '@' + version)
        dsc_names = [filename for filename in hashes if filename.endswith('.dsc')]
        require(len(dsc_names) == 1, 'Expected one DSC: ' + name)
        archives = []
        for filename, pair in sorted(hashes.items()):
            require(filename not in expected_archives or expected_archives[filename] == pair,
                    'Conflicting archive basename: ' + filename)
            expected_archives[filename] = pair
            require(digest(archives_dir / filename) == pair, 'Archive SHA256/size mismatch: ' + filename)
            urls = sorted({base + quote(directory + '/' + filename, safe='/+~.-') for _, _, _, base in matches})
            archives.append({'name': filename, 'sha256': pair[0], 'bytes': pair[1], 'url': urls[0]})
        dsc = dsc_record((archives_dir / dsc_names[0]).read_text(encoding='utf-8'))
        require(dsc.get('Source') == name and dsc.get('Version') == version, 'DSC identity mismatch: ' + name)
        member_hashes = checksums(dsc.get('Checksums-Sha256', ''), basenames=True)
        require(member_hashes == {filename: pair for filename, pair in hashes.items() if filename != dsc_names[0]},
                'DSC member SHA256/size mismatch: ' + name)
        result['sources'].append({'name': name, 'version': version, 'archives': archives,
                                  'indexes': sorted({index for _, _, index, _ in matches}),
                                  'dsc_payload_sha256_verified': True})
    actual_archives = {path.name for path in archives_dir.iterdir()}
    require(actual_archives == set(expected_archives), 'Archive set differs from selected exact sources')
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--inventory', type=Path, required=True)
    parser.add_argument('--lists', type=Path, required=True)
    parser.add_argument('--archives', type=Path, required=True)
    parser.add_argument('--keyring', type=Path, default=Path('/usr/share/keyrings/ubuntu-archive-keyring.gpg'))
    parser.add_argument('--output', type=Path)
    args = parser.parse_args()
    try:
        result = verify(args.inventory, args.lists, args.archives, args.keyring)
        payload = json.dumps(result, indent=2, sort_keys=True) + '\n'
        if args.output:
            output = args.output.absolute()
            require(not any(path.is_symlink() for path in (output, *output.parents)), 'Symlink output or ancestor')
            with output.open('x', encoding='utf-8') as stream:
                stream.write(payload)
        else:
            print(payload, end='')
    except (ValueError, OSError, KeyError, TypeError, EOFError, lzma.LZMAError) as exc:
        parser.exit(1, 'Verification failed: ' + str(exc) + '\n')


if __name__ == '__main__':
    main()
