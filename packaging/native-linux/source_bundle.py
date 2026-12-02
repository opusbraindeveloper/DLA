"""Assemble verified native source archives and exact certifi source for review.

No extraction, installation, publishing or claim of complete licence clearance.
The output is exclusively created and contains deterministic tar metadata.
"""
import argparse
import hashlib
import io
import json
from pathlib import Path, PurePosixPath
import tarfile

from sources import verify


def hash_file(path):
    if path.is_symlink() or any(p.is_symlink() for p in path.absolute().parents):
        raise ValueError('Symlink input path')
    h = hashlib.sha256()
    with path.open('rb') as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b''):
            h.update(block)
    return h.hexdigest()


def certifi_source(inventory, archive, origin):
    record = json.loads(origin.read_text())
    matches = [d for d in inventory['distributions'] if d['name'] == 'certifi' and d['scope'] == 'shipped']
    if len(matches) != 1 or record['version'] != matches[0]['version']:
        raise ValueError('Certifi source version does not match inventory')
    if archive.is_symlink() or not archive.is_file() or archive.name != record['name_on_disk']:
        raise ValueError('Invalid certifi archive')
    if hash_file(archive) != record['sha256'] or archive.stat().st_size != record['bytes']:
        raise ValueError('Certifi archive hash/size mismatch')
    prefix = 'certifi-' + record['version'] + '/'
    expected = {prefix + item['wheel_member']: item['source_sha256']
                for group in ('payload', 'embedded_modules') for item in inventory[group]
                if item.get('distribution') == matches[0]['id']}
    ids = {item['id'] for group in ('payload', 'embedded_modules') for item in inventory[group]
           if item.get('distribution') == matches[0]['id']}
    if not expected or ids != set(matches[0]['files']):
        raise ValueError('Incomplete certifi inventory coverage')
    license_hashes = set(matches[0]['license_file_hashes'].values())
    checked = {}
    with tarfile.open(archive, 'r:*') as source:
        seen = set()
        for member in source:
            name = member.name
            path = PurePosixPath(name)
            if path.is_absolute() or '..' in path.parts or name in seen:
                raise ValueError('Unsafe or duplicate certifi archive member')
            seen.add(name)
            if name in expected or name == prefix + 'LICENSE':
                if not member.isfile() or member.size > 4 * 1024 * 1024:
                    raise ValueError('Invalid certifi source member')
                sha = hashlib.sha256(source.extractfile(member).read()).hexdigest()
                if name in expected and sha != expected[name]:
                    raise ValueError('Certifi source bytes differ from frozen input')
                if name.endswith('/LICENSE') and sha not in license_hashes:
                    raise ValueError('Certifi licence differs from packaged text')
                checked[name] = sha
    if set(checked) != set(expected) | {prefix + 'LICENSE'}:
        raise ValueError('Missing certifi source or licence member')
    return dict(record, inventory_source_files=checked)


def add_bytes(tar, name, data):
    member = tarfile.TarInfo(name)
    member.size = len(data)
    member.mode = 0o644
    tar.addfile(member, io.BytesIO(data))


def verify_companion(path, inventory_sha256, inventory_binding=None):
    """Check the delivered tar against its bound inventory and archive hashes."""
    archive_hash = hash_file(path)
    with tarfile.open(path, 'r:') as tar:
        members = tar.getmembers()
        by_name = {m.name: m for m in members}
        if len(by_name) != len(members) or any(not m.isfile() for m in members):
            raise ValueError('Duplicate or nonregular companion member')
        def document(name):
            member = by_name[name]
            if member.size > 4 * 1024 * 1024:
                raise ValueError('Oversized companion manifest')
            return json.loads(tar.extractfile(member).read())
        native, certifi = document('native-manifest.json'), document('certifi-source.json')
        if native['inventory_sha256'] != inventory_sha256 or native.get('inventory_binding') != inventory_binding:
            raise ValueError('Source companion belongs to a different inventory')
        expected = {}
        for source in native['sources']:
            for item in source['archives']:
                name = item['name']
                if PurePosixPath(name).name != name or name in ('', '.', '..'):
                    raise ValueError('Unsafe companion archive basename')
                pair = (item['sha256'], item['bytes'])
                if 'sources/' + name in expected and expected['sources/' + name] != pair:
                    raise ValueError('Conflicting companion archive')
                expected['sources/' + name] = pair
        certifi_name = certifi['name_on_disk']
        if PurePosixPath(certifi_name).name != certifi_name or 'sources/' + certifi_name in expected:
            raise ValueError('Unsafe or conflicting certifi archive basename')
        expected['sources/' + certifi_name] = (certifi['sha256'], certifi['bytes'])
        if set(by_name) != set(expected) | {'README.txt', 'native-manifest.json', 'certifi-source.json'}:
            raise ValueError('Unexpected companion member set')
        for name, (sha, size) in expected.items():
            digest = hashlib.sha256()
            with tar.extractfile(by_name[name]) as stream:
                for block in iter(lambda: stream.read(1024 * 1024), b''):
                    digest.update(block)
            if by_name[name].size != size or digest.hexdigest() != sha:
                raise ValueError('Companion archive hash/size mismatch')
    return {'filename': path.name, 'sha256': archive_hash, 'bytes': path.stat().st_size,
            'inventory_sha256': inventory_sha256, 'native_source_packages': len(native['sources']),
            **({'inventory_binding': inventory_binding} if inventory_binding is not None else {}),
            'source_archives': len(expected), 'license_clearance': False}


def assemble(manifest, archives, certifi, certifi_archive, output):
    if output.is_symlink() or any(p.is_symlink() for p in output.absolute().parents):
        raise ValueError('Symlink output path')
    files = {}
    for source in manifest['sources']:
        for entry in source['archives']:
            name = entry['name']
            if PurePosixPath(name).name != name or name in ('', '.', '..'):
                raise ValueError('Invalid archive basename')
            if name in files and files[name][1] != entry['sha256']:
                raise ValueError('Conflicting archive hashes')
            files[name] = (archives / name, entry['sha256'], entry['bytes'])
    if certifi_archive.name in files:
        raise ValueError('Duplicate native/certifi archive name')
    files[certifi_archive.name] = (certifi_archive, certifi['sha256'], certifi['bytes'])
    for path, sha, size in files.values():
        if path.is_symlink() or not path.is_file() or hash_file(path) != sha or path.stat().st_size != size:
            raise ValueError('Source archive changed before packaging')
    instructions = (
        'DLA dev12 source companion — private review artifact\n\n'
        'sources/ contains complete upstream and distribution source archives for the\n'
        'native source package versions identified in native-manifest.json, plus certifi.\n'
        'The inventory SHA256 binds this companion to the audited original frozen build.\n'
        'Preserve the DSC, upstream archive, Debian patch archive and signatures together.\n'
        'On an isolated development host, dpkg-source -x <package>.dsc reconstructs the\n'
        'distribution source tree; do not execute arbitrary extracted build scripts.\n'
        'Source files retain their original licences and copyright. No blanket MIT grant\n'
        'applies to these components. The certifi source files and licence were compared\n'
        'byte-for-byte by SHA256 against the frozen build inputs.\n\n'
        'This is not a complete DLA release source tree, an external-runtime inventory,\n'
        'a licence clearance or public source-hosting service. See the DLA repository\n'
        'research/packaging/pygobject/README.md for the tested modified-library rebuild.\n'
    ).encode()
    with output.open('xb') as stream, tarfile.open(fileobj=stream, mode='w') as tar:
        add_bytes(tar, 'README.txt', instructions)
        add_bytes(tar, 'native-manifest.json', (json.dumps(manifest, indent=2, sort_keys=True) + '\n').encode())
        add_bytes(tar, 'certifi-source.json', (json.dumps(certifi, indent=2, sort_keys=True) + '\n').encode())
        for name, (path, sha, size) in sorted(files.items()):
            member = tarfile.TarInfo('sources/' + name)
            member.size, member.mode = size, 0o644
            with path.open('rb') as source:
                tar.addfile(member, source)
    # Re-read all final bytes; reject a changed input or incomplete write.
    with tarfile.open(output, 'r:') as tar:
        for name, (_, sha, size) in files.items():
            member = tar.getmember('sources/' + name)
            digest = hashlib.sha256()
            with tar.extractfile(member) as stream:
                for block in iter(lambda: stream.read(1024 * 1024), b''):
                    digest.update(block)
            if member.size != size or digest.hexdigest() != sha:
                raise ValueError('Packaged source bytes failed verification')
    return {'sha256': hash_file(output), 'bytes': output.stat().st_size,
            'source_archives': len(files), 'native_source_packages': len(manifest['sources']),
            'packaged_source_bytes_verified': True, 'published': False}


def main():
    p = argparse.ArgumentParser(description=__doc__)
    for name in ('inventory', 'lists', 'archives', 'certifi-archive', 'certifi-origin', 'output'):
        p.add_argument('--' + name, type=Path, required=True)
    args = p.parse_args()
    manifest = verify(args.inventory, args.lists, args.archives)
    certifi = certifi_source(json.loads(args.inventory.read_text()), args.certifi_archive, args.certifi_origin)
    print(json.dumps(assemble(manifest, args.archives, certifi, args.certifi_archive, args.output), indent=2))


if __name__ == '__main__':
    main()
