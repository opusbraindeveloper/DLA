"""Check PyPI source inputs against an exact private Linux candidate."""
import argparse
import hashlib
import json
from pathlib import Path, PurePosixPath
import subprocess
import tarfile
from tempfile import TemporaryDirectory
import zipfile

from compare_candidates import candidate
from notices import verify_for_bundle
from prepare_media_wheel import prepare
from source_bundle import add_bytes, verify_companion
from verify_candidate import sha256, verify_extraction


COVERED_IN_COMPANION = {'certifi', 'pygobject'}


def source_hashes(path, wanted):
    """Compare ordinary members at the source root or a conventional src layout."""
    found = {}
    with tarfile.open(path, 'r:*') as source:
        for member in source:
            member_path = PurePosixPath(member.name)
            if not member.isfile() or member_path.is_absolute() or '..' in member_path.parts:
                continue
            name = PurePosixPath(*member_path.parts[1:]).as_posix().removeprefix('src/')
            if name in wanted:
                if name in found:
                    raise ValueError(f'Ambiguous source member: {name}')
                with source.extractfile(member) as content:
                    found[name] = hashlib.file_digest(content, 'sha256').hexdigest()
    return found


def audit(args):
    root = args.candidate.resolve(strict=True)
    identity, artifacts = candidate(root)
    receipt = json.loads((root / 'candidate-verified.json').read_text())
    inputs = json.loads(args.pypi_receipt.read_text())
    inventory_path = root / 'inventory.json'
    inventory = json.loads(inventory_path.read_text())
    if inputs['inventory_sha256'] != sha256(inventory_path):
        raise ValueError('PyPI acquisition receipt belongs to a different inventory')
    selected = {row['name']: row for row in inputs['components']}
    distributions = {row['name']: row for row in inventory['distributions']}
    if (selected.keys() != distributions.keys() - COVERED_IN_COMPANION
            or len(selected) != len(inputs['components'])):
        raise ValueError('Missing or duplicate source distribution records')
    archives = {}
    report = {}
    payload = [row for group in ('payload', 'embedded_modules', 'runtime_scripts', 'bootloaders')
               for row in inventory[group]]
    for name, item in sorted(selected.items()):
        dist = distributions[name]
        filename = item['filename']
        if (dist['version'] != item['version'] or dist['scope'] != item['scope']
                or item['status'] != 'verified_source_archive' or PurePosixPath(filename).name != filename
                or not filename.endswith('.tar.gz') or filename in archives):
            raise ValueError(f'Unexpected Python source distribution: {name}')
        path = args.archives / filename
        if path.is_symlink() or path.stat().st_size != item['bytes'] or sha256(path) != item['sha256']:
            raise ValueError(f'Changed Python source archive: {filename}')
        archives[filename] = path
        expected = {row['wheel_member']: row['source_sha256'] for row in payload
                    if row.get('distribution') == dist['id'] and row.get('wheel_member')
                    and row.get('source_sha256')}
        found = source_hashes(path, expected)
        report[name] = dict(item,
                            frozen_input_matches=sum(found.get(k) == v for k, v in expected.items()),
                            frozen_inputs_absent_from_sdist=sorted(expected.keys() - found.keys()),
                            frozen_inputs_with_different_bytes=sorted(k for k in found if found[k] != expected[k]))

    bundle = root / 'build-a/dist/dla-native-poc'
    notices = root / 'build-a/notices'
    snapshot = root / 'snapshot'
    native = verify_companion(root / receipt['component_source_companion'],
                              **receipt['artifact_inventory_binding'])
    notice = verify_for_bundle(notices, bundle, identity['version'], inventory_path, snapshot / 'LICENSE')
    yt = distributions['yt-dlp']
    if sha256(args.upstream_media_wheel) != yt['upstream_wheel_sha256']:
        raise ValueError('Different upstream media wheel')
    yt_archive = archives[selected['yt-dlp']['filename']]
    with zipfile.ZipFile(args.upstream_media_wheel) as original:
        expected_modules = {name: hashlib.sha256(original.read(name)).hexdigest()
                            for name in original.namelist() if name.startswith('yt_dlp/') and name.endswith('.py')}
    if not expected_modules or source_hashes(yt_archive, expected_modules) != expected_modules:
        raise ValueError('Upstream media Python modules differ from the source archive')

    with TemporaryDirectory(prefix='dla-source-audit-') as temporary:
        work = Path(temporary)
        rebuilt = work / f"yt_dlp-{yt['version']}-{yt['wheel_build']}-py3-none-any.whl"
        if prepare(args.upstream_media_wheel, rebuilt) != yt['wheel_sha256']:
            raise ValueError('The media wheel transformation failed to reproduce the inventory wheel')
        packaged, = (row for row in inventory['payload'] if row.get('distribution') == yt['id'])
        if sha256(bundle / packaged['name']) != sha256(rebuilt):
            raise ValueError('The rebuilt media wheel differs from the packaged wheel')
        extracted = work / 'extracted'
        subprocess.run(['dpkg-deb', '--extract', root / receipt['package'], extracted], check=True)
        extracted_report = verify_extraction(bundle, extracted, snapshot, notices,
                                             root / receipt['component_source_companion'], native)
    result = {
        'candidate': identity, 'artifacts': artifacts, 'candidate_inventory_sha256': sha256(inventory_path),
        'verified_notice_texts_per_copy': notice['texts_verified'], 'application_license_copies_verified': 2,
        'native_and_certifi_companion': native, 'extracted_payload': extracted_report,
        'python_source_archives_verified': len(archives),
        'frozen_inputs_matched_to_sdist': sum(item['frozen_input_matches'] for item in report.values()),
        'python_sources': report, 'yt_dlp_upstream_python_modules_matched': len(expected_modules),
        'yt_dlp_packaged_wheel_reproduced': True, 'license_clearance': False, 'published': False,
    }
    return result, archives


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ('candidate', 'pypi-receipt', 'archives', 'upstream-media-wheel', 'output'):
        parser.add_argument('--' + name, type=Path, required=True)
    args = parser.parse_args()
    if args.output.exists() or args.output.is_symlink():
        parser.error('Choose a new private source archive')
    result, archives = audit(args)
    index = (json.dumps(result, indent=2) + '\n').encode('utf-8')
    with args.output.open('xb') as stream, tarfile.open(fileobj=stream, mode='w') as archive:
        add_bytes(archive, 'source-audit.json', index)
        for name, path in sorted(archives.items()):
            member = tarfile.TarInfo('sources/' + name)
            member.size = path.stat().st_size
            member.mode = 0o644
            with path.open('rb') as source:
                archive.addfile(member, source)
    with tarfile.open(args.output) as archive:
        if archive.extractfile('source-audit.json').read() != index:
            raise ValueError('Source audit manifest changed in the final archive')
        expected = {row['filename']: row['sha256'] for row in result['python_sources'].values()}
        for name, digest in expected.items():
            with archive.extractfile('sources/' + name) as content:
                if hashlib.file_digest(content, 'sha256').hexdigest() != digest:
                    raise ValueError(f'Source archive changed while packaging: {name}')
    result['private_python_source_companion_sha256'] = sha256(args.output)
    print(json.dumps(result, indent=2))


if __name__ == '__main__':
    main()
