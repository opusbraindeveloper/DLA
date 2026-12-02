"""Build and verify a private Linux candidate twice with provisioned local inputs."""
from __future__ import annotations

import argparse
import configparser
import hashlib
import json
import os
from pathlib import Path
import platform
import re
import stat
import subprocess
import sys
import tarfile

from package_layout import (COMMAND, DESKTOP_ENTRY, DOCUMENTATION, EXECUTABLE,
                            FROZEN_NAME, ICON, LEGACY_PACKAGE, PACKAGE, RUNTIME)


def sha256(path):
    with path.open('rb') as stream:
        return hashlib.file_digest(stream, 'sha256').hexdigest()


def verify_source_path_prefixes(snapshot, prefixes):
    """Reject known private path prefixes in source names, links and bytes."""
    needles = set(map(os.fsencode, prefixes))
    if not needles or any(len(needle) > 4096 or len(needle) < 3
                          or not needle.startswith(b'/') or not needle.endswith(b'/') for needle in needles):
        raise ValueError('Source prefixes must be non-root absolute paths ending in a slash')
    overlap = max(map(len, needles)) - 1

    def contains(value):
        return any(needle in value for needle in needles)

    def file_contains(path):
        tail = b''
        with path.open('rb') as stream:
            while block := stream.read(128 * 1024):
                data = tail + block
                if contains(data):
                    return True
                tail = data[-overlap:]
        return False

    checked = matches = 0
    for path in snapshot.rglob('*'):
        mode = path.lstat().st_mode
        if stat.S_ISDIR(mode):
            continue
        checked += 1
        name = b'/' + os.fsencode(path.relative_to(snapshot).as_posix())
        match = contains(name)
        if stat.S_ISLNK(mode):
            match = match or contains(os.fsencode(os.readlink(path)))
        elif stat.S_ISREG(mode):
            match = match or file_contains(path)
        else:
            raise ValueError('Unexpected entry during source prefix check')
        matches += match
    if matches:
        raise ValueError(f'Forbidden source path prefix found in {matches} entries')
    return {'entries_checked': checked, 'prefixes_checked': len(needles), 'matches': 0}


def payload(root):
    entries = {}
    for path in root.rglob('*'):
        mode = path.lstat().st_mode
        if stat.S_ISDIR(mode):
            continue
        name = path.relative_to(root).as_posix()
        if stat.S_ISLNK(mode):
            entries[name] = ('link', os.readlink(path))
        elif stat.S_ISREG(mode):
            entries[name] = ('file', stat.S_IMODE(mode), sha256(path))
        else:
            raise ValueError(f'Unexpected package entry: {name}')
    return entries


def verify_extraction(bundle, extracted, snapshot, notices, companion, expected_receipt):
    runtime = extracted / RUNTIME
    expected = payload(bundle)
    actual = payload(runtime)
    notice_entries = payload(notices)
    packaged_docs = {'LICENSE', 'SOURCE-COMPANION.json', 'SOURCE-COMPANION.txt'}
    extra_runtime = packaged_docs | {'THIRD-PARTY-NOTICES/' + name for name in notice_entries}
    if (actual.keys() != expected.keys() | extra_runtime
            or any(actual.get(name) != entry for name, entry in expected.items())):
        raise ValueError('Extracted runtime differs from the corresponding frozen build')
    static = payload(runtime / '_internal/drive_downloader/static')
    if not static or static != payload(snapshot / 'drive_downloader/static'):
        raise ValueError('Extracted UI assets differ from the Git snapshot')
    doc = extracted / DOCUMENTATION
    doc_entries = payload(doc)
    if (doc_entries.keys() != notice_entries.keys() | packaged_docs
            or any(doc_entries[name] != entry or actual['THIRD-PARTY-NOTICES/' + name] != entry
                   for name, entry in notice_entries.items())):
        raise ValueError('Extracted notices differ from the verified notice files')
    licence_hash = sha256(snapshot / 'LICENSE')
    for entry in (doc_entries['LICENSE'], actual['LICENSE']):
        if entry[0] != 'file' or entry[2] != licence_hash:
            raise ValueError('Extracted application licence differs from the Git snapshot')
    sbom_hash = sha256(notices / 'sbom.cdx.json')
    for directory in (doc, runtime):
        notice_dir = runtime / 'THIRD-PARTY-NOTICES' if directory == runtime else doc
        if sha256(notice_dir / 'sbom.cdx.json') != sbom_hash:
            raise ValueError('Extracted SBOM differs from the validated document')
        receipt = json.loads((directory / 'SOURCE-COMPANION.json').read_text())
        if receipt != expected_receipt or receipt['sha256'] != sha256(companion):
            raise ValueError('Extracted source receipt does not identify the companion')
    return {'payload_entries': len(expected), 'ui_assets': len(static), 'sbom_sha256': sbom_hash}


def verify_candidate(args):
    repo = args.repo.resolve(strict=True)
    env = {key: value for key, value in os.environ.items()
           if key not in ('PYTHONHOME', 'PYTHONPATH', 'GIT_DIR', 'GIT_WORK_TREE', 'GIT_INDEX_FILE')}
    env.update(TZ='UTC', LC_ALL='C.UTF-8', PYTHONNOUSERSITE='1',
               PYTHONDONTWRITEBYTECODE='1', GIT_NO_REPLACE_OBJECTS='1')
    git = ['git', '-C', repo]
    commit = subprocess.check_output(
        [*git, 'rev-parse', '--verify', '--end-of-options', args.commit + '^{commit}'],
        text=True, env=env).strip()
    if not re.fullmatch(r'[a-f0-9]{40}|[a-f0-9]{64}', commit):
        raise ValueError('Git did not return an exact commit identity')
    epoch = int(subprocess.check_output([*git, 'show', '-s', '--format=%ct', commit], text=True, env=env))
    env['SOURCE_DATE_EPOCH'] = str(epoch)
    root = args.output.absolute()
    os.umask(0o022)
    root.mkdir(mode=0o700)
    snapshot = root / 'snapshot'
    snapshot.mkdir()
    archive = root / 'source.tar'
    subprocess.run([*git, 'archive', '--format=tar', '--output', archive, commit], check=True, env=env)
    with tarfile.open(archive) as source:
        source.extractall(snapshot, filter='data')
    scripts = snapshot / 'packaging/native-linux'
    metadata = snapshot / 'research/packaging/sources'
    logs = root / 'logs'
    logs.mkdir()
    manifest = root / 'source-manifest.json'
    inventory = root / 'inventory.json'
    companion = root / f'dla-{args.version}-component-sources.tar'
    package_name = f'{PACKAGE}_{args.version}_amd64.deb'

    def run(stage, *command, input_bytes=None):
        print(stage, flush=True)
        log = logs / f'{stage}.log'
        with log.open('xb') as stream:
            try:
                subprocess.run(command, env=env, cwd=root, check=True, input=input_bytes,
                               stdout=stream, stderr=subprocess.STDOUT)
            except subprocess.CalledProcessError as error:
                raise ValueError(f'{stage} failed; see {log}') from error

    def script(stage, name, *options, python=sys.executable):
        run(stage, python, '-B', scripts / (name + '.py'), *options)

    script('source-manifest', 'source_snapshot', 'create', '--repo', repo,
           '--commit', commit, '--output', manifest)
    script('source-verification', 'source_snapshot', 'verify', '--repo', repo,
           '--manifest', manifest, '--snapshot', snapshot, '--expected-commit', commit)
    source_result = json.loads((logs / 'source-verification.log').read_text())
    source_path_check = None
    if args.forbid_source_path_prefix:
        print('source-path-prefixes', flush=True)
        source_path_check = verify_source_path_prefixes(snapshot, args.forbid_source_path_prefix)
        if source_path_check['entries_checked'] != source_result['files']:
            raise ValueError('Source path scan did not cover the verified snapshot')
    runs = (root / 'build-a', root / 'build-b')
    for work in runs:
        script(work.name, 'build', '--source-root', snapshot, '--source-commit', commit,
               '--source-repository', repo, '--source-manifest', manifest, '--work-dir', work,
               '--wheelhouse', args.wheelhouse, '--media-backend-wheel', args.media_wheel,
               '--media-ffmpeg', args.ffmpeg, '--media-ffprobe', args.ffprobe)
    bundles = [work / 'dist' / FROZEN_NAME for work in runs]
    if payload(bundles[0]) != payload(bundles[1]):
        raise ValueError('Frozen builds differ in paths, modes, link targets or bytes')
    first, second = runs
    audit_inventories = (inventory, second / inventory.name)
    companions = (companion, second / companion.name)
    for work, bundle, audit_inventory, component_sources in zip(runs, bundles, audit_inventories,
                                                                companions, strict=True):
        script(f'{work.name}-inventory', 'inventory', '--build-dir', work / 'build/dla', '--bundle', bundle,
               '--venv', work / 'venv', '--wheels-dir', work / 'wheels', '--output', audit_inventory,
               '--artifact-roots', work, snapshot, python=work / 'venv/bin/python')
        script(f'{work.name}-component-sources', 'source_bundle', '--inventory', audit_inventory,
               '--lists', args.source_lists, '--archives', args.source_archives,
               '--certifi-archive', args.certifi_archive,
               '--certifi-origin', metadata / 'certifi-source-match.json', '--output', component_sources)
        notices = work / 'notices'
        script(f'{work.name}-build-notices', 'notices', '--inventory', audit_inventory,
               '--output', work / 'build-notices', '--version', args.version)
        script(f'{work.name}-notices', 'notices', '--inventory', audit_inventory, '--output', notices,
               '--version', args.version, '--runtime-only')
        script(f'{work.name}-deb', 'make_deb', '--bundle', bundle, '--work-dir', work / 'deb',
               '--output', work / package_name, '--version', args.version, '--inventory', audit_inventory,
               '--notices', notices, '--source-companion', component_sources)
    run('compare-component-sources', 'cmp', *companions)
    primary, repeat = (work / package_name for work in runs)
    run('compare-packages', 'cmp', primary, repeat)
    notices = first / 'notices'
    sbom_result = root / 'sbom-validation.json'
    script('sbom', 'validate_sbom', '--bom', notices / 'sbom.cdx.json', '--schema-dir', args.schemas,
           '--origins', snapshot / 'research/packaging/cyclonedx-schema-origins.json',
           '--result', sbom_result, python=args.audit_python)
    extracted = root / 'extracted'
    run('extract', 'dpkg-deb', '--extract', primary, extracted)
    package_result = json.loads((first / 'deb/deb-result.json').read_text())
    extracted_result = verify_extraction(bundles[0], extracted, snapshot, notices, companion,
                                         package_result['source_companion'])
    for field, expected in {'Package': PACKAGE, 'Conflicts': LEGACY_PACKAGE, 'Replaces': LEGACY_PACKAGE}.items():
        stage = f'debian-field-{field.lower()}'
        run(stage, 'dpkg-deb', '--field', primary, field)
        if (logs / f'{stage}.log').read_text().strip() != expected:
            raise ValueError(f'Unexpected Debian package field: {field}')
    command = extracted / COMMAND
    if not command.is_symlink() or os.readlink(command) != f'/{EXECUTABLE}':
        raise ValueError('Packaged CLI link does not identify the installed executable')
    desktop = configparser.ConfigParser(interpolation=None)
    with (extracted / DESKTOP_ENTRY).open() as stream:
        desktop.read_file(stream)
    if (any(desktop.get('Desktop Entry', key, fallback=None) != value for key, value in
            {'Name': 'DownLoadAnything', 'Exec': f'/{EXECUTABLE}', 'Icon': f'/{ICON}'}.items())
            or not (extracted / ICON).is_file()):
        raise ValueError('Packaged desktop entry does not identify DownLoadAnything and its icon')
    binary = extracted / EXECUTABLE
    run('cli-help', binary, '--help')
    help_text = (logs / 'cli-help.log').read_text()
    if any(flag not in help_text for flag in ('--drive-api-key-file', '--enable-supervised-dash')):
        raise ValueError('Frozen launcher is missing the Drive or DASH option')
    run('worker-preflight', binary, '--media-dash-fetch-worker', input_bytes=b'{}\n')
    if json.loads((logs / 'worker-preflight.log').read_text()).get('ok') is not False:
        raise ValueError('Frozen DASH worker did not reject the incomplete request')
    receipt = {
        'candidate_verified': True, 'version': args.version,
        'source_commit': commit, 'source_tree': source_result['tree'],
        'source_files_verified': source_result['files'], 'source_date_epoch': epoch,
        'source_tar_sha256': sha256(archive), 'source_manifest_sha256': sha256(manifest),
        'source_path_prefix_check': source_path_check,
        'same_host_deb_bytes_identical': True,
        'shared_packaging_inputs': ['source snapshot', 'commit epoch', 'provisioned dependency inputs'],
        'independent_packaging_inventories': [
            {'path': str(path.relative_to(root)), 'sha256': sha256(path)} for path in audit_inventories
        ],
        'artifact_inventory_binding': {
            key: package_result['source_companion'][key] for key in ('inventory_sha256', 'inventory_binding')
        },
        'package_name': PACKAGE, 'package': str(primary.relative_to(root)), 'package_sha256': sha256(primary),
        'component_source_companion': companion.name, 'component_sources_sha256': sha256(companion),
        'extracted': extracted_result, 'sbom': json.loads(sbom_result.read_text()),
        'build_platform': platform.platform(), 'python': platform.python_version(),
        'installed': False, 'published': False, 'license_clearance': False,
    }
    with (root / 'candidate-verified.json').open('x') as stream:
        json.dump(receipt, stream, indent=2)
        stream.write('\n')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ('repo', 'output', 'wheelhouse', 'media-wheel', 'ffmpeg', 'ffprobe',
                 'source-lists', 'source-archives', 'certifi-archive', 'schemas', 'audit-python'):
        parser.add_argument('--' + name, type=Path, required=True)
    parser.add_argument('--commit', required=True)
    parser.add_argument('--version', required=True)
    parser.add_argument('--forbid-source-path-prefix', action='append', default=[],
                        help='Reject this literal absolute prefix in the source snapshot. Repeat for more prefixes.')
    args = parser.parse_args()
    if not re.fullmatch(r'[0-9][0-9A-Za-z.+~-]*', args.version):
        parser.error('Use a Debian version without an epoch or path separators')
    for name, value in vars(args).items():
        if isinstance(value, Path) and name != 'output':
            # Invoking the venv's Python path preserves its environment.
            value = value.absolute()
            if not value.exists():
                parser.error(f'Absent local input: --{name.replace("_", "-")}')
            setattr(args, name, value)
    try:
        verify_candidate(args)
    except (OSError, ValueError, subprocess.CalledProcessError, tarfile.TarError) as error:
        parser.exit(1, f'{error}\n')
    print(args.output / 'candidate-verified.json')


if __name__ == '__main__':
    main()
