"""Check the actual Linux frozen bundle, including its embedded Python archive.

Run using the pinned PyInstaller build environment. This checks the candidate's
resource boundary and required runtime contents; it is not a licence clearance.
"""
import argparse
import hashlib
import json
from pathlib import Path

from PyInstaller.archive.readers import CArchiveReader


REQUIRED_TYPELIBS = ('WebKit2-4.1.typelib', 'JavaScriptCore-4.1.typelib', 'Soup-3.0.typelib')
REQUIRED_MODULE = 'drive_downloader.github_releases'
_RESOURCE_PREFIXES = (
    '_internal/share/', '_internal/etc/', '_internal/gio_modules/',
    '_internal/lib/gdk-pixbuf/', '_internal/lib/gdk-pixbuf-2.0/',
    '_internal/locale/', '_internal/fonts/', '_internal/themes/', '_internal/icons/',
)
_RESOURCE_SUFFIXES = ('.gschema.xml', '.gschema.override', '.ttf', '.otf', '.woff', '.woff2', '.pcf', '.bdf', '.mo')
_RESOURCE_NAMES = {'gschemas.compiled', 'mime.cache', 'loaders.cache', 'giomodule.cache'}


def check_bundle(bundle):
    bundle = Path(bundle).resolve(strict=True)
    executable = bundle / 'dla-native-poc'
    if not executable.is_file() or executable.is_symlink():
        raise ValueError('Frozen executable is missing or is a symlink')
    names = sorted(path.relative_to(bundle).as_posix() for path in bundle.rglob('*')
                   if path.is_file() or path.is_symlink())
    resources = [name for name in names if name.startswith(_RESOURCE_PREFIXES)
                 or Path(name).name in _RESOURCE_NAMES or name.endswith(_RESOURCE_SUFFIXES)]
    if resources:
        raise ValueError('Unapproved host resources: ' + ', '.join(resources))
    missing = [name for name in REQUIRED_TYPELIBS
               if not (bundle / '_internal/gi_typelibs' / name).is_file()]
    if missing:
        raise ValueError('Required GI typelibs are missing: ' + ', '.join(missing))
    archive = CArchiveReader(str(executable))
    embedded = archive.open_embedded_archive('PYZ.pyz')
    if REQUIRED_MODULE not in embedded.toc:
        raise ValueError('Required frozen Python module is missing: ' + REQUIRED_MODULE)
    return {'executable_sha256': hashlib.sha256(executable.read_bytes()).hexdigest(),
            'payload_files': len(names), 'embedded_python_modules': len(embedded.toc),
            'required_typelibs': list(REQUIRED_TYPELIBS), 'github_module_present': True,
            'unapproved_host_resources': []}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--bundle', type=Path, required=True)
    args = parser.parse_args()
    try:
        result = check_bundle(args.bundle)
    except (ValueError, OSError) as error:
        parser.exit(1, str(error) + '\n')
    print(json.dumps(result, indent=2))


if __name__ == '__main__':
    main()
