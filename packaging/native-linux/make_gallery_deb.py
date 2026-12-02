"""Package a verified private gallery runtime for the normal Debian launcher."""

import argparse
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import subprocess
import tarfile
from tempfile import TemporaryDirectory

from prepare_release_review import DYNAMIC_NOTICES
from verify_candidate import sha256


PACKAGE = 'downloadanything-gallery'
EXECUTABLES = {'node', 'chromium/chrome-headless-shell'}
REQUIRED = DYNAMIC_NOTICES | EXECUTABLES | {'playwright/package.json'}


def unpack(archive, runtime, expected):
    if not REQUIRED <= expected.keys():
        raise ValueError('The browser inventory is incomplete')
    seen = set()
    with tarfile.open(archive, 'r|gz') as bundle:
        for member in bundle:
            path = PurePosixPath(member.name)
            if (not member.isfile() or not path.parts or path.is_absolute() or '..' in path.parts
                    or member.name != path.as_posix() or member.name in seen
                    or member.name not in expected):
                raise ValueError('Invalid browser archive member')
            mode = 0o755 if member.name in EXECUTABLES else 0o644
            if member.mode != mode or member.size != expected[member.name]['bytes']:
                raise ValueError(f'Unexpected mode or size for {member.name}')
            target = runtime.joinpath(*path.parts)
            target.parent.mkdir(parents=True, exist_ok=True)
            with bundle.extractfile(member) as source, target.open('xb') as output:
                digest = hashlib.sha256()
                while chunk := source.read(1024 * 1024):
                    output.write(chunk)
                    digest.update(chunk)
            if digest.hexdigest() != expected[member.name]['sha256']:
                raise ValueError(f'Changed bytes for {member.name}')
            target.chmod(mode)
            seen.add(member.name)
    if seen != expected.keys():
        raise ValueError('Some inventoried browser files are missing')


def build(archive, inventory, output, epoch):
    record = json.loads(inventory.read_text())
    if record['private_trial_only'] is not True or sha256(archive) != record['runtime_sha256']:
        raise ValueError('The archive does not match the private browser inventory')
    version = record['browser']
    if not isinstance(version, str) or not all(part.isascii() and part.isdecimal() for part in version.split('.')):
        raise ValueError('Invalid Chromium version')
    output = output.absolute()
    if output.exists() or output.is_symlink():
        raise FileExistsError(output)
    with TemporaryDirectory(prefix='.dla-gallery-', dir=output.parent) as temporary:
        stage = Path(temporary) / 'stage'
        runtime = stage / 'usr/lib' / PACKAGE
        unpack(archive, runtime, record['files'])
        docs = stage / 'usr/share/doc' / PACKAGE
        docs.mkdir(parents=True)
        (docs / 'inventory.json').write_bytes(inventory.read_bytes())
        (docs / 'copyright').write_text(
            'Private browser trial companion. See the component license files under\n'
            '/usr/lib/downloadanything-gallery/licenses and the notices in the\n'
            'Chromium and Playwright directories.\n')
        (stage / 'DEBIAN').mkdir()
        size = sum(path.stat().st_size for path in stage.rglob('*') if path.is_file())
        (stage / 'DEBIAN/control').write_text(
            f'Package: {PACKAGE}\nVersion: {version}-1\nArchitecture: amd64\n'
            'Maintainer: DLA private candidate\nSection: net\nPriority: optional\n'
            f'Installed-Size: {(size + 1023) // 1024}\n'
            'Depends: downloadanything (>= 0.3.0-dev16+integration70), bubblewrap, libasound2t64, libgbm1\n'
            'Description: Browser for the private DownLoadAnything gallery trial\n'
            ' Supplies the isolated renderer used by the regular DLA desktop entry.\n')
        for path in (stage, *stage.rglob('*')):
            if path.is_dir():
                path.chmod(0o755)
            os.utime(path, (epoch, epoch))
        staged_deb = Path(temporary) / 'gallery.deb'
        subprocess.run(['dpkg-deb', '--root-owner-group', '--threads-max=1', '-Zgzip',
                        '--build', stage, staged_deb], check=True,
                       env=dict(os.environ, SOURCE_DATE_EPOCH=str(epoch)))
        output.hardlink_to(staged_deb)
    return {'package': PACKAGE, 'version': version + '-1', 'sha256': sha256(output),
            'runtime_sha256': record['runtime_sha256'], 'inventory_sha256': sha256(inventory),
            'runtime_files_verified': len(record['files']), 'published': False}


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ('archive', 'inventory', 'output'):
        parser.add_argument(name, type=Path)
    parser.add_argument('--epoch', required=True, type=int)
    args = parser.parse_args()
    if args.epoch < 0:
        parser.error('The epoch must be nonnegative')
    print(json.dumps(build(args.archive, args.inventory, args.output, args.epoch), indent=2))
