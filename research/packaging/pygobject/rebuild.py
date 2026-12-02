#!/usr/bin/env python3
"""Rebuild the verification-only PyGObject variant in a new private directory.

Requires the authenticated evidence set, Ubuntu 24.04 amd64 compiler/GLib/
Python development environment, distro pycairo and standard dpkg/patch tools.
Does not install system packages or change the application/live data.
"""
import argparse
import json
import os
from pathlib import Path
import shutil
import subprocess

from verify_sources import verify


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--evidence-root', type=Path, required=True)
    parser.add_argument('--work-dir', type=Path, required=True)
    args = parser.parse_args()
    evidence = args.evidence_root.absolute()
    verified = verify(evidence, Path('/usr/share/keyrings/ubuntu-archive-keyring.gpg'))
    work = args.work_dir.absolute()
    if any(p.is_symlink() for p in (work, *work.parents)):
        parser.error('Work directory must not traverse a symlink')
    work.mkdir(parents=True, exist_ok=False)
    (work / 'source-verification.json').write_text(json.dumps(verified, indent=2) + '\n')
    env = dict(os.environ, PYTHONNOUSERSITE='1')
    log = work / 'rebuild.log'

    def run(command, cwd=work, capture=False):
        result = subprocess.run([str(x) for x in command], cwd=cwd, env=env,
                                stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
        with log.open('ab') as stream:
            stream.write(result.stdout)
        result.check_returncode()
        return result.stdout.decode() if capture else None

    source = work / 'source'
    # Archive-authenticated DSC bytes, not an independently trusted uploader key.
    run(['dpkg-source', '--no-check', '-x', evidence / 'downloads/pygobject_3.48.2-1.dsc', source])
    run(['patch', '--batch', '-p1', '-i', Path(__file__).with_name('verification-only.patch').resolve()], cwd=source)
    root = work / 'toolroot'
    for archive in sorted((evidence / 'downloads').glob('*.deb')):
        run(['dpkg-deb', '-x', archive, root])
    for pc in (root / 'usr').rglob('*.pc'):
        # Private headers/tool paths, including absolute FreeType variables.
        pc.write_text(pc.read_text().replace('/usr', str(root / 'usr')))
    for link in (root / 'usr/lib/x86_64-linux-gnu').glob('*.so'):
        if link.is_symlink() and not link.exists():
            target = Path('/usr/lib/x86_64-linux-gnu') / link.readlink()
            if target.exists():
                link.unlink()
                link.symlink_to(target)
    bindings = work / 'binding-site'
    bindings.mkdir()
    shutil.copytree('/usr/lib/python3/dist-packages/cairo', bindings / 'cairo')
    shutil.copytree(root / 'usr/include/pycairo', bindings / 'cairo/include', dirs_exist_ok=True)
    for item in Path('/usr/lib/python3/dist-packages').glob('pycairo-*.egg-info'):
        if item.is_dir():
            shutil.copytree(item, bindings / item.name)
        else:
            shutil.copy2(item, bindings / item.name)
    env.update(PYTHONPATH=f'{root}/usr/lib/python3/dist-packages:{bindings}',
               PATH=f'{root}/usr/bin:' + os.environ['PATH'],
               PKG_CONFIG_PATH=f'{root}/usr/lib/x86_64-linux-gnu/pkgconfig:{root}/usr/lib/pkgconfig')
    meson = ['/usr/bin/python3', root / 'usr/bin/meson']
    build, prefix = work / 'build', work / 'installed'
    run(meson + ['setup', build, source, '--prefix=' + str(prefix),
                 '-Dpython=/usr/bin/python3', '-Dtests=false', '-Dpycairo=enabled', '--wrap-mode=nofallback'])
    run([root / 'usr/bin/ninja', '-C', build, '-j2'])
    run(meson + ['install', '-C', build, '--no-rebuild'])
    site = prefix / 'lib/python3/dist-packages'
    for item in bindings.iterdir():
        if item.is_dir():
            shutil.copytree(item, site / item.name)
        else:
            shutil.copy2(item, site / item.name)
    env['PYTHONPATH'] = str(site)
    output = run(['/usr/bin/python3', '-c',
                  'import gi; gi.require_version("Gtk", "3.0"); from gi.repository import Gtk; '
                  'import gi._gi_cairo; assert gi._gi._dla_rebuild_probe == "dla-pygobject-c-rebuilt-20261106"'], capture=True)
    assert 'DLA_PYGOBJECT_REBUILT_PYTHON_AND_C_OK' in output
    print(json.dumps({'rebuilt_c_and_python_import_passed': True, 'gi_root': str(site)}))


if __name__ == '__main__':
    main()
