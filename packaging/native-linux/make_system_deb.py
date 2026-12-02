"""Build the Ubuntu Debian using the distribution's GTK, Python and FFmpeg."""
import argparse
from email.parser import BytesParser
import hashlib
import io
import json
import os
from pathlib import Path
import re
import subprocess
import tarfile
import tempfile
import zipfile

from package_layout import COMMAND, DESKTOP_ENTRY, DOCUMENTATION, EXECUTABLE, LEGACY_PACKAGE, PACKAGE, RUNTIME

DEPENDENCIES = (
    'python3 (>= 3.12)', 'python3-requests', 'python3-urllib3 (>= 2)', 'python3-bs4',
    'python3-gi', 'gir1.2-gtk-3.0', 'gir1.2-webkit2-4.1 (>= 2.52.6)',
    'ffmpeg (>= 7:6.1)', 'bubblewrap', 'ca-certificates', 'shared-mime-info',
)
APP = 'drive_downloader'
LAUNCHER = '''#!/usr/bin/python3 -IB
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parent))
from drive_downloader.__main__ import main

if __name__ == '__main__':
    raise SystemExit(main(['desktop', *sys.argv[1:]]))
'''


def source_snapshot(repo, revision, stage):
    command = ['git', '-C', str(repo)]
    commit = subprocess.check_output(
        [*command, 'rev-parse', '--verify', '--end-of-options', revision + '^{commit}'],
        text=True,
    ).strip()
    epoch = int(subprocess.check_output([*command, 'show', '-s', '--format=%ct', commit], text=True))
    tree = subprocess.check_output([*command, 'rev-parse', commit + '^{tree}'], text=True).strip()
    archive = subprocess.check_output([
        *command, 'archive', '--format=tar', commit,
        APP, 'LICENSE', 'packaging/native-linux/requirements-media.lock',
    ])
    with tarfile.open(fileobj=io.BytesIO(archive)) as source:
        for member in source.getmembers():
            if not (member.isdir() or member.isreg()):
                raise ValueError('Source snapshot contains an unsupported file type')
        source.extractall(stage, filter='data')
    return commit, tree, epoch, hashlib.sha256(archive).hexdigest()


def install_media_wheel(wheel, lock, backend, docs):
    (version, digest), = re.findall(r'^yt-dlp==([0-9.]+) --hash=sha256:([a-f0-9]{64})$', lock, re.M)
    build, = re.findall(r'^# Wheel build: ([0-9][A-Za-z0-9_]*)$', lock, re.M)
    name = f'yt_dlp-{version}-{build}-py3-none-any.whl'
    with wheel.open('rb') as stream:
        raw = stream.read(4 * 1024 * 1024 + 1)
    if wheel.name != name or len(raw) > 4 * 1024 * 1024 or hashlib.sha256(raw).hexdigest() != digest:
        raise ValueError('Media wheel differs from the source lock')
    backend.mkdir()
    (backend / name).write_bytes(raw)
    (backend / 'use-ubuntu-ffmpeg').touch()
    prefix = f'yt_dlp-{version}.dist-info/'
    with zipfile.ZipFile(io.BytesIO(raw)) as archive:
        metadata = BytesParser().parsebytes(archive.read(prefix + 'METADATA'))
        licences = metadata.get_all('License-File', [])
        if not licences or len(set(licences)) != len(licences):
            raise ValueError('Invalid media wheel licence metadata')
        target = docs / 'yt-dlp-licenses'
        target.mkdir()
        for licence in licences:
            if licence in ('.', '..') or not re.fullmatch(r'[A-Za-z0-9_.-]+', licence):
                raise ValueError('Invalid media wheel licence filename')
            (target / licence).write_bytes(archive.read(prefix + 'licenses/' + licence))
    return {'filename': name, 'sha256': digest, 'license_documents': len(licences)}


def build(repo, revision, wheel, version, output):
    if not re.fullmatch(r'[0-9][A-Za-z0-9.+~-]*', version):
        raise ValueError('Invalid Debian version')
    if output.exists():
        raise FileExistsError(output)
    with tempfile.TemporaryDirectory(prefix='dla-ubuntu-deb-') as scratch:
        scratch = Path(scratch)
        snapshot = scratch / 'source'
        snapshot.mkdir()
        commit, tree, epoch, source_hash = source_snapshot(repo, revision, snapshot)
        stage = scratch / 'package'
        runtime = stage / RUNTIME
        runtime.mkdir(parents=True)
        (snapshot / APP).rename(runtime / APP)
        docs = stage / DOCUMENTATION
        docs.mkdir(parents=True)
        (snapshot / 'LICENSE').rename(docs / 'copyright')
        lock = (snapshot / 'packaging/native-linux/requirements-media.lock').read_text()
        media = install_media_wheel(wheel, lock, runtime / APP / 'backends', docs)
        (docs / 'SOURCE.json').write_text(json.dumps({
            'source_commit': commit, 'source_tree': tree, 'selected_source_sha256': source_hash,
            'media_wheel': media, 'ubuntu_dependencies': DEPENDENCIES,
        }, indent=2, sort_keys=True) + '\n')
        launcher = stage / EXECUTABLE
        launcher.write_text(LAUNCHER)
        launcher.chmod(0o755)
        command = stage / COMMAND
        command.parent.mkdir(parents=True)
        command.symlink_to(f'/{EXECUTABLE}')
        desktop = stage / DESKTOP_ENTRY
        desktop.parent.mkdir(parents=True)
        desktop.write_text(
            '[Desktop Entry]\nType=Application\nName=DownLoadAnything\n'
            f'Exec=/{COMMAND}\nIcon=/{RUNTIME}/{APP}/static/brand.svg\n'
            'Terminal=false\nCategories=Network;FileTransfer;\n'
        )
        control = stage / 'DEBIAN/control'
        control.parent.mkdir()
        control.write_text(
            f'Package: {PACKAGE}\nVersion: {version}\nArchitecture: amd64\n'
            'Maintainer: Opus Brain Developer\nSection: net\nPriority: optional\n'
            f'Depends: {", ".join(DEPENDENCIES)}\n'
            f'Conflicts: {LEGACY_PACKAGE}\nReplaces: {LEGACY_PACKAGE}\n'
            'Description: DLA desktop downloader for Ubuntu 24.04\n'
            ' Review and save individual public YouTube videos.\n'
        )
        for path in (stage, *stage.rglob('*')):
            if not path.is_symlink():
                path.chmod(0o755 if path.is_dir() or path == launcher else 0o644)
            os.utime(path, (epoch, epoch), follow_symlinks=False)
        with tempfile.TemporaryDirectory(prefix='.dla-ubuntu-', dir=output.parent) as temp_output:
            candidate = Path(temp_output) / output.name
            subprocess.run(
                ['dpkg-deb', '--root-owner-group', '--threads-max=1', '-Zxz', '-z6',
                 '--build', stage, candidate],
                check=True, env={**os.environ, 'SOURCE_DATE_EPOCH': str(epoch)},
            )
            os.link(candidate, output)  # Atomic publication without overwriting an existing file.


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--repo', type=Path, required=True)
    parser.add_argument('--commit', required=True)
    parser.add_argument('--media-wheel', type=Path, required=True)
    parser.add_argument('--version', required=True)
    parser.add_argument('--output', type=Path, required=True)
    args = parser.parse_args()
    build(args.repo, args.commit, args.media_wheel, args.version, args.output)


if __name__ == '__main__':
    main()
