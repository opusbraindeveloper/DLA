"""Inventory actual frozen bytes and their local build origins, without licensing claims.

Run in the pinned PyInstaller build venv. Private evidence paths are retained;
component IDs contain only package names and versions. No network is used.
"""
import argparse
import ast
import base64
from collections import defaultdict
import configparser
import csv
from email.parser import BytesParser
import hashlib
from importlib import metadata
from importlib import util as import_util
import io
import json
import marshal
from pathlib import Path
import re
import subprocess
import zipfile


NATIVE_SITE = Path('/usr/lib/python3/dist-packages')
NATIVE_WHEELS = Path('/usr/share/python-wheels')
MEDIA_WHEEL_DIR = '_internal/drive_downloader/backends/'
MAX_MEDIA_WHEEL_BYTES = 4 * 1024 * 1024


def _hash(path):
    digest = hashlib.sha256()
    with Path(path).open('rb') as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b''):
            digest.update(chunk)
    return digest.hexdigest()


def _canonical_name(name):
    return re.sub(r'[-_.]+', '-', name).lower()


def _toc(path):
    return ast.literal_eval(path.read_text(encoding='utf-8'))


def _triples(values):
    return [value for value in values if isinstance(value, (list, tuple)) and len(value) == 3
            and all(isinstance(part, str) for part in value)]


def _member_module(name):
    if not name.endswith('.pyc') or name.startswith('/') or '..' in name.split('/'):
        raise ValueError('Unexpected base-library archive member: ' + name)
    module = name[:-4].replace('/', '.')
    return module[:-9] if module.endswith('.__init__') else module


def _installed_distributions(site_packages, wheels_dir, lock_path):
    wheel_records = {}
    for wheel in sorted(wheels_dir.glob('*.whl')):
        with zipfile.ZipFile(wheel) as archive:
            names = [name for name in archive.namelist()
                     if re.fullmatch(r'[^/]+\.dist-info/METADATA', name)]
            if len(names) != 1:
                raise ValueError('Wheel has ambiguous metadata: ' + wheel.name)
            raw = archive.read(names[0])
            message = BytesParser().parsebytes(raw)
            key = (_canonical_name(message['Name']), message['Version'])
            if key in wheel_records:
                raise ValueError('Multiple wheels for one installed distribution: ' + str(key))
            wheel_records[key] = {'wheel_path': str(wheel.resolve()), 'wheel_sha256': _hash(wheel),
                                  'wheel_metadata_sha256': hashlib.sha256(raw).hexdigest()}
    locked = lock_path.read_text() if lock_path.is_file() else ''
    result, owners = {}, {}
    for dist in metadata.distributions(path=[str(site_packages)]):
        name, version = _canonical_name(dist.metadata['Name']), dist.version
        ident = name + '@' + version
        if ident in result:
            raise ValueError('Duplicate installed distribution: ' + ident)
        location = Path(dist._path).resolve()
        licence_files = []
        if location.is_dir():
            licence_files = sorted(str(path.resolve()) for path in location.rglob('*')
                                   if path.is_file() and any(token in path.name.lower()
                                                            for token in ('license', 'copying', 'notice', 'authors')))
        for entry in dist.files or ():
            path = Path(dist.locate_file(entry))
            if path.is_file() and any(token in path.name.lower() for token in ('license', 'copying', 'notice', 'authors')):
                licence_files.append(str(path.resolve()))
        licence_files = sorted(set(licence_files))
        info = {'id': ident, 'name': name, 'version': version, 'scope': 'build',
                'also_build_tool': True, 'metadata_path': str(location),
                'metadata_sha256': _hash(location / 'METADATA') if (location / 'METADATA').is_file()
                else _hash(location) if location.is_file() else None,
                'license_files': licence_files,
                'license_file_hashes': {path: _hash(path) for path in licence_files},
                'declared_license': dist.metadata.get('License-Expression') or dist.metadata.get('License'),
                'files': []}
        wheel = wheel_records.get((name, version))
        if wheel:
            info.update(wheel, origin='local-wheel', wheel_hash_locked=wheel['wheel_sha256'] in locked)
            info['metadata_matches_wheel'] = info['metadata_sha256'] == wheel['wheel_metadata_sha256']
            expected_licences = {}
            with zipfile.ZipFile(info['wheel_path']) as archive:
                for path in licence_files:
                    resolved = Path(path)
                    member = resolved.relative_to(site_packages).as_posix() if resolved.is_relative_to(site_packages) else None
                    expected_licences[path] = (hashlib.sha256(archive.read(member)).hexdigest()
                                              if member is not None and archive.namelist().count(member) == 1 else None)
            info['license_file_wheel_hashes'] = expected_licences
            info['license_files_match_wheel'] = all(digest is not None and digest == info['license_file_hashes'][path]
                                                   for path, digest in expected_licences.items())
        else:
            info.update(origin='installed-metadata-only', wheel_sha256=None, wheel_hash_locked=False)
        result[ident] = info
        for entry in dist.files or ():
            path = str(Path(dist.locate_file(entry)).resolve())
            if path in owners and owners[path] != ident:
                raise ValueError('Installed file has ambiguous distribution ownership: ' + path)
            owners[path] = ident
    return result, owners


def _bundled_media_distribution(source, payload, lock_path):
    """Attribute the intact worker wheel without installing or importing it."""
    lock = lock_path.read_text()
    matches = re.findall(r'^yt-dlp==([0-9.]+) --hash=sha256:([0-9a-f]{64})$', lock, re.MULTILINE)
    builds = re.findall(r'^# Wheel build: ([0-9][a-zA-Z0-9_]*)$', lock, re.MULTILINE)
    if len(matches) != 1:
        raise ValueError('Media wheel has no unique pinned lock record')
    version, expected = matches[0]
    prefix = f'yt_dlp-{version}'
    if len(builds) > 1:
        raise ValueError('Media wheel has ambiguous build tags')
    build = builds[0] if builds else None
    filename = prefix + (f'-{build}' if build else '') + '-py3-none-any.whl'
    source = Path(source).resolve(strict=True)
    if source.name != filename or payload['name'] != MEDIA_WHEEL_DIR + filename:
        raise ValueError('Unexpected media wheel path')
    with source.open('rb') as stream:
        raw = stream.read(MAX_MEDIA_WHEEL_BYTES + 1)
    digest = hashlib.sha256(raw).hexdigest()
    if (len(raw) > MAX_MEDIA_WHEEL_BYTES or digest != expected
            or payload['sha256'] != digest):
        raise ValueError('Media wheel bytes differ from the pinned input')
    metadata_path = prefix + '.dist-info/METADATA'
    with zipfile.ZipFile(io.BytesIO(raw)) as wheel:
        names = wheel.namelist()
        if names.count(metadata_path) != 1:
            raise ValueError('Media wheel has ambiguous metadata')
        metadata_raw = wheel.read(metadata_path)
        message = BytesParser().parsebytes(metadata_raw)
        if message['Name'] != 'yt-dlp' or message['Version'] != version:
            raise ValueError('Media wheel metadata does not match its lock')
        derivation = {}
        if build:
            wheel_headers = BytesParser().parsebytes(wheel.read(prefix + '.dist-info/WHEEL'))
            origin = json.loads(wheel.read(prefix + '.dist-info/dla-derivation.json'))
            upstream_hash = origin.get('upstream_sha256')
            if (wheel_headers['Build'] != build or origin.get('upstream_version') != version
                    or not isinstance(upstream_hash, str) or not re.fullmatch(r'[0-9a-f]{64}', upstream_hash)):
                raise ValueError('Media wheel derivation does not match its lock')
            derivation = {'wheel_build': build, 'upstream_wheel_sha256': upstream_hash}
        licences = {}
        for name in message.get_all('License-File', []):
            if not re.fullmatch(r'[A-Za-z0-9_.-]+', name) or name in ('.', '..'):
                raise ValueError('Invalid media wheel license member')
            member = prefix + '.dist-info/licenses/' + name
            if names.count(member) != 1 or member in licences:
                raise ValueError('Media wheel license member is missing or duplicated')
            licences[member] = hashlib.sha256(wheel.read(member)).hexdigest()
        if not licences:
            raise ValueError('Media wheel does not declare license files')
    ident = 'yt-dlp@' + version
    item_id = 'payload#' + payload['name']
    payload.update(id=item_id, source_path=str(source), source_sha256=digest,
                   classification='python-distribution-wheel', distribution=ident)
    return {'id': ident, 'name': 'yt-dlp', 'version': version, 'scope': 'shipped',
            'also_build_tool': False, 'origin': 'bundled-locked-wheel',
            'wheel_path': str(source), 'wheel_sha256': digest, 'wheel_hash_locked': True,
            'wheel_metadata_sha256': hashlib.sha256(metadata_raw).hexdigest(),
            'wheel_license_files': licences, 'license_files': [], 'license_file_hashes': {},
            'declared_license': message.get('License-Expression') or message.get('License'),
            'files': [item_id], **derivation}


def _dpkg_owners(paths):
    """Query actual package databases in batches; retain unowned paths explicitly."""
    result = defaultdict(set)
    ordered = sorted(set(paths))
    for start in range(0, len(ordered), 200):
        query = subprocess.run(['dpkg-query', '-S', *ordered[start:start + 200]],
                               capture_output=True, text=True, check=False)
        if query.returncode not in (0, 1):
            raise RuntimeError('dpkg ownership query failed')
        for line in query.stdout.splitlines():
            if ': ' not in line:
                continue
            owner, path = line.split(': ', 1)
            if path in ordered:
                result[path].update(owner.split(', '))
    return result


def _dpkg_packages(names):
    if not names:
        return {}
    fields = '${binary:Package}\t${Version}\t${source:Package}\t${source:Version}\n'
    query = subprocess.run(['dpkg-query', '-W', '-f=' + fields, *sorted(names)],
                           capture_output=True, text=True, check=False)
    if query.returncode:
        raise RuntimeError('dpkg package metadata query failed')
    result = {}
    for line in query.stdout.splitlines():
        name, version, source_name, source_version = line.split('\t')
        document = Path('/usr/share/doc') / name.split(':', 1)[0] / 'copyright'
        result[name] = {'id': name + '@' + version, 'name': name, 'version': version,
                        'source_name': source_name, 'source_version': source_version,
                        'copyright_path': str(document) if document.is_file() else None,
                        'copyright_sha256': _hash(document) if document.is_file() else None,
                        'files': []}
    return result


def _verify_native_pip(info, site, wheel):
    """Verify a distro ensurepip wheel, including install-generated files.

    Comparing installed source alone would miss changed cached bytecode or
    console wrappers. Bytecode is compared with compilation of verified source;
    nothing from the inspected package is imported or executed.
    """
    site, wheel = Path(site), Path(wheel)
    metadata_dir = Path(info['metadata_path'])
    prefix = metadata_dir.name
    venv = site.parents[2]
    record = metadata_dir / 'RECORD'
    with zipfile.ZipFile(wheel) as archive:
        members = {name for name in archive.namelist() if not name.endswith('/')}
        if len(members) != len([name for name in archive.namelist() if not name.endswith('/')]):
            raise ValueError('Bootstrap wheel contains duplicate members')
        if (prefix + '/METADATA' not in members
                or archive.read(prefix + '/METADATA') != (metadata_dir / 'METADATA').read_bytes()):
            raise ValueError('Bootstrap METADATA differs from installed metadata')
        if any(Path(name).is_absolute() or '..' in Path(name).parts for name in members):
            raise ValueError('Bootstrap wheel contains unsafe paths')
        entries = list(csv.reader(record.read_text().splitlines()))
        if any(len(row) != 3 for row in entries) or len({row[0] for row in entries}) != len(entries):
            raise ValueError('Bootstrap installed RECORD is malformed or duplicated')
        names = {row[0] for row in entries}
        if not members <= names:
            raise ValueError('Bootstrap wheel members are missing from installed RECORD')
        expected_installed = {str(path.relative_to(site)) for root in (site / 'pip', metadata_dir)
                              for path in root.rglob('*') if path.is_file() or path.is_symlink()}
        if expected_installed != {name for name in names if not name.startswith('../')}:
            raise ValueError('Bootstrap installation contains unrecorded or missing files')
        config = configparser.ConfigParser(interpolation=None)
        config.read_string(archive.read(prefix + '/entry_points.txt').decode('utf-8'))
        console = dict(config['console_scripts'])
        tree = ast.parse(archive.read('pip/_vendor/distlib/scripts.py'))
        templates = [node.value.value for node in tree.body if isinstance(node, ast.Assign)
                     and any(isinstance(target, ast.Name) and target.id == 'SCRIPT_TEMPLATE' for target in node.targets)
                     and isinstance(node.value, ast.Constant) and isinstance(node.value.value, str)]
        if len(templates) != 1:
            raise ValueError('Bootstrap console-script template is unsupported')
        verified, counts = [], defaultdict(int)
        for name, encoded_hash, size in entries:
            path = (site / name).resolve()
            if not path.is_relative_to(venv) or not path.is_file() or (site / name).is_symlink():
                raise ValueError('Bootstrap RECORD refers outside the venv or to a missing/linked file')
            raw = path.read_bytes()
            digest = hashlib.sha256(raw).hexdigest()
            if size and (not size.isdigit() or int(size) != len(raw)):
                raise ValueError('Bootstrap installed RECORD size mismatch: ' + name)
            if encoded_hash:
                expected = 'sha256=' + base64.urlsafe_b64encode(hashlib.sha256(raw).digest()).rstrip(b'=').decode('ascii')
                if encoded_hash != expected:
                    raise ValueError('Bootstrap installed RECORD hash mismatch: ' + name)
            if name in members and name != prefix + '/RECORD':
                if raw != archive.read(name):
                    raise ValueError('Bootstrap wheel bytes differ from installation: ' + name)
                kind = 'wheel-member'
            elif name.endswith('.pyc'):
                source = Path(import_util.source_from_cache(str(path)))
                source_name = source.relative_to(site).as_posix()
                if source_name not in members or source.read_bytes() != archive.read(source_name):
                    raise ValueError('Bootstrap bytecode has no verified wheel source: ' + name)
                if raw[:4] != import_util.MAGIC_NUMBER or len(raw) < 16:
                    raise ValueError('Bootstrap bytecode header is incompatible: ' + name)
                optimization = re.search(r'\.opt-([12])\.pyc$', name)
                expected = compile(source.read_bytes(), str(source), 'exec', dont_inherit=True,
                                   optimize=int(optimization[1]) if optimization else 0)
                actual = marshal.loads(raw[16:])
                if actual != expected or actual.co_filename != expected.co_filename:
                    raise ValueError('Bootstrap bytecode differs from verified source: ' + name)
                kind = 'generated-bytecode-verified'
            elif name == prefix + '/INSTALLER' and raw == b'pip\n':
                kind = 'generated-installer'
            elif name == prefix + '/REQUESTED' and raw == b'':
                kind = 'generated-request-marker'
            elif name == prefix + '/RECORD' and not encoded_hash and not size:
                kind = 'generated-record'
            elif path.parent == venv / 'bin' and path.name in console:
                interpreters = {str(venv / 'bin' / name).encode() for name in ('python', 'python3', 'python3.12')}
                module, function = console[path.name].split(':', 1)
                expected = templates[0] % {'module': module, 'import_name': function.split('.')[0], 'func': function}
                allowed = {b'#!' + executable + b'\n' + expected.encode() for executable in interpreters}
                # Pinned pip/distlib uses this exact POSIX trampoline when the
                # interpreter path exceeds the Linux shebang limit. Compare
                # every byte, including argv forwarding; never execute it.
                for executable in interpreters:
                    if len(executable) + 3 > 127 and re.fullmatch(rb'[/A-Za-z0-9_.+-]+', executable):
                        allowed.add(b"#!/bin/sh\n'''exec' " + executable
                                    + b' "$0" "$@"\n' + b"' '''\n" + expected.encode())
                if raw not in allowed:
                    raise ValueError('Bootstrap console wrapper differs from wheel entry point: ' + name)
                kind = 'generated-console-wrapper-verified'
            else:
                raise ValueError('Bootstrap installed file is not accounted for: ' + name)
            counts[kind] += 1
            verified.append({'name': name, 'sha256': digest, 'size': len(raw), 'kind': kind})
    return {'record_sha256': _hash(record), 'verified_file_counts': dict(sorted(counts.items())),
            'verified_files': verified, 'verification': 'wheel members exact; generated bytecode and wrappers verified'}


def _native_bootstrap_origin(info, site):
    if info['name'] != 'pip' or info['origin'] != 'installed-metadata-only':
        return
    candidates = sorted(NATIVE_WHEELS.glob('pip-*.whl'))
    for wheel in candidates:
        try:
            evidence = _verify_native_pip(info, site, wheel)
            owners = _dpkg_owners([str(wheel)])
            if len(owners.get(str(wheel), ())) != 1:
                raise ValueError('Bootstrap native wheel package ownership is missing or ambiguous')
            owner = next(iter(owners[str(wheel)]))
            native = _dpkg_packages({owner})[owner]
        except (ValueError, OSError, KeyError, TypeError, EOFError, zipfile.BadZipFile) as error:
            info['bootstrap_verification_error'] = str(error)
            continue
        info.update(origin='native-bootstrap-wheel', wheel_path=str(wheel), wheel_sha256=_hash(wheel),
                    wheel_hash_locked=False, bootstrap_locked=True,
                    bootstrap_lock_scope='Post-build exact local wheel evidence; not a pre-build or PyPI lock',
                    native_origin={key: value for key, value in native.items() if key != 'files'},
                    native_bootstrap=evidence)
        info.pop('bootstrap_verification_error', None)
        return


class _Origins:
    def __init__(self, site_packages, distributions, file_owners, application_roots, entry_points, build_dir):
        self.site = site_packages
        self.distributions, self.file_owners = distributions, file_owners
        self.application_roots = application_roots
        self.entry_points = entry_points
        self.build_dir = build_dir
        self.records, self.unresolved = [], []

    def attach(self, item, source):
        item['id'] = item.get('container', 'payload') + '#' + item['name']
        if not source:
            self.unresolved.append({'item': item['name'], 'reason': 'No recorded source mapping'})
            return
        source = Path(source).resolve()
        item['source_path'] = str(source)
        if not source.is_file():
            self.unresolved.append({'item': item['name'], 'reason': 'Recorded source file is missing',
                                    'source_path': str(source)})
            return
        item['source_sha256'] = _hash(source)
        dist = self.file_owners.get(str(source))
        # Ubuntu bindings are copied with .egg-info but no RECORD. Verify their
        # exact corresponding distro files rather than invent wheel ownership.
        relative = source.relative_to(self.site) if source.is_relative_to(self.site) else None
        distro_original = None
        if relative and relative.parts[0] in ('gi', 'cairo'):
            name = 'pygobject' if relative.parts[0] == 'gi' else 'pycairo'
            matches = [ident for ident, info in self.distributions.items() if info['name'] == name]
            original = NATIVE_SITE / relative
            if len(matches) == 1 and original.is_file() and _hash(original) == item['source_sha256']:
                dist, distro_original = matches[0], original
        if dist:
            item['distribution'] = dist
            info = self.distributions[dist]
            info['scope'] = 'shipped'
            info['files'].append(item['id'])
            if info.get('wheel_path'):
                if not relative:
                    item['unmodified_from_wheel'] = False
                    self.unresolved.append({'item': item['name'], 'reason': 'Wheel-owned source has no site-packages member mapping',
                                            'source_path': str(source)})
                else:
                    member = relative.as_posix()
                    item['wheel_member'] = member
                    try:
                        with zipfile.ZipFile(info['wheel_path']) as wheel:
                            if wheel.namelist().count(member) != 1:
                                raise ValueError('Wheel member is missing or duplicated')
                            expected = hashlib.sha256(wheel.read(member)).hexdigest()
                        item['wheel_source_sha256'] = expected
                        # This describes exact source-file bytes, not legal
                        # modification status or licence applicability.
                        item['unmodified_from_wheel'] = expected == item['source_sha256']
                        if not item['unmodified_from_wheel']:
                            self.unresolved.append({'item': item['name'],
                                                    'reason': 'Shipped source bytes differ from pinned wheel member',
                                                    'source_path': str(source), 'wheel_member': member})
                    except (KeyError, ValueError, OSError, zipfile.BadZipFile) as error:
                        item['unmodified_from_wheel'] = False
                        self.unresolved.append({'item': item['name'], 'reason': 'Wheel source mapping cannot be verified',
                                                'source_path': str(source), 'detail': str(error)})
        if distro_original:
            item['original_path'] = str(distro_original)
        elif source.is_relative_to(Path('/usr')) or source.is_relative_to(Path('/lib')):
            item['original_path'] = str(source)
        elif dist:
            item['classification'] = 'python-distribution'
        elif source in self.entry_points or any(source.is_relative_to(root) for root in self.application_roots):
            item['classification'] = 'application'
        elif source.is_relative_to(self.build_dir):
            item['classification'] = 'generated-build-output'
        else:
            self.unresolved.append({'item': item['name'], 'reason': 'Source has no distribution, package or application mapping',
                                    'source_path': str(source)})
        self.records.append(item)

    def finish_native(self):
        candidates = {}
        for item in self.records:
            if 'original_path' not in item:
                continue
            original = Path(item['original_path'])
            paths = [str(original), str(original.resolve())]
            if str(original).startswith('/lib/'):
                paths.append('/usr' + str(original))
            candidates[id(item)] = sorted(set(paths))
        ownership = _dpkg_owners(path for paths in candidates.values() for path in paths)
        selected = {}
        for item in self.records:
            paths = candidates.get(id(item))
            if paths is None:
                continue
            owners = set().union(*(ownership.get(path, set()) for path in paths))
            if len(owners) != 1:
                self.unresolved.append({'item': item['name'], 'reason': 'Native source package ownership missing or ambiguous',
                                        'original_path': item['original_path'], 'owners': sorted(owners)})
                continue
            selected[id(item)] = next(iter(owners))
        packages = _dpkg_packages(set(selected.values()))
        for item in self.records:
            owner = selected.get(id(item))
            if owner:
                item['package'] = packages[owner]['id']
                packages[owner]['files'].append({'name': item['name'], 'id': item['id'],
                                                'container': item.get('container'), 'original_path': item['original_path'],
                                                'sha256': item['source_sha256']})
        return sorted(packages.values(), key=lambda value: value['id'])


def create_inventory(build_dir, bundle, site_packages, *, wheels_dir=None, lock_path=None):
    from PyInstaller.archive.readers import CArchiveReader

    build_dir, bundle, site_packages = (Path(path).resolve(strict=True) for path in (build_dir, bundle, site_packages))
    wheels_dir = Path(wheels_dir).resolve() if wheels_dir else site_packages.parents[3] / 'wheels'
    lock_path = Path(lock_path) if lock_path else Path(__file__).with_name('requirements-build.lock')
    media_lock_path = Path(__file__).with_name('requirements-media.lock')
    analysis = _toc(build_dir / 'Analysis-00.toc')
    collect = _triples(_toc(build_dir / 'COLLECT-00.toc')[0])
    pure = _triples(_toc(build_dir / 'PYZ-00.toc')[1])
    pkg = _triples(_toc(build_dir / 'PKG-00.toc')[2])
    exe = _toc(build_dir / 'EXE-00.toc')
    source_modules = dict((name, source) for values in analysis if isinstance(values, list)
                          for name, source, kind in _triples(values) if kind.startswith('PYMODULE'))
    source_modules.update((name, source) for name, source, _ in pure)
    distributions, file_owners = _installed_distributions(site_packages, wheels_dir, lock_path)
    application_roots = [Path(path).resolve() for path in analysis[1]
                         if (Path(path) / 'drive_downloader').is_dir()]
    origins = _Origins(site_packages, distributions, file_owners, application_roots,
                       {Path(path).resolve() for path in analysis[0]}, build_dir)
    executable = bundle / 'dla-native-poc'
    if executable.is_symlink():
        raise ValueError('Executable must not be a symlink')
    archive = CArchiveReader(str(executable))
    payload, embedded_modules, runtime_scripts = [], [], []
    expected = {}
    for name, source, kind in collect:
        relative = name if kind == 'EXECUTABLE' else '_internal/' + name
        if relative in expected or Path(relative).is_absolute() or '..' in Path(relative).parts:
            raise ValueError('Unsafe or duplicate COLLECT destination: ' + relative)
        expected[relative] = (source, kind)
    for path in sorted(bundle.rglob('*')):
        if not path.is_file() and not path.is_symlink():
            continue
        relative = path.relative_to(bundle).as_posix()
        if path.is_symlink():
            payload.append({'name': relative, 'symlink_target': str(path.readlink()), 'type': 'symlink'})
            origins.unresolved.append({'item': relative, 'reason': 'Symlink payload needs explicit source mapping'})
            continue
        item = {'name': relative, 'sha256': _hash(path), 'size': path.stat().st_size, 'type': 'file'}
        payload.append(item)
        if relative not in expected:
            origins.unresolved.append({'item': relative, 'reason': 'Payload is absent from COLLECT'})
            continue
        source, kind = expected[relative]
        item['collect_type'] = kind
        if relative.startswith(MEDIA_WHEEL_DIR) and relative.endswith('.whl'):
            distribution = _bundled_media_distribution(source, item, media_lock_path)
            if distribution['id'] in distributions:
                raise ValueError('Bundled media distribution is also installed in the build environment')
            distributions[distribution['id']] = distribution
            continue
        origins.attach(item, source)
        if item.get('source_sha256') != item['sha256']:
            origins.unresolved.append({'item': relative, 'reason': 'Payload bytes differ from recorded COLLECT source'})
    missing = sorted(set(expected) - {item['name'] for item in payload})
    origins.unresolved.extend({'item': name, 'reason': 'COLLECT payload is missing'} for name in missing)
    pyz = archive.open_embedded_archive('PYZ.pyz')
    for name in sorted(pyz.toc):
        raw = pyz.extract(name, raw=True)
        item = {'name': name, 'container': 'PYZ.pyz', 'embedded_sha256': hashlib.sha256(raw).hexdigest() if raw is not None else None}
        embedded_modules.append(item)
        if raw is None:
            item['classification'] = 'namespace-package'
        else:
            origins.attach(item, source_modules.get(name))
    pkg_sources = {name: (source, kind) for name, source, kind in pkg if kind in ('PYMODULE', 'PYSOURCE')}
    for name in sorted(archive.toc):
        if name == 'PYZ.pyz':
            continue
        raw = archive.extract(name)
        item = {'name': name, 'container': 'executable', 'embedded_sha256': hashlib.sha256(raw).hexdigest()}
        source, kind = pkg_sources.get(name, (None, None))
        if kind == 'PYSOURCE':
            runtime_scripts.append(item)
        else:
            embedded_modules.append(item)
            if name in source_modules:
                source = source_modules[name]
            elif name.startswith('pyimod'):
                source = str(site_packages / 'PyInstaller/loader' / (name + '.py'))
        origins.attach(item, source)
    with zipfile.ZipFile(bundle / '_internal/base_library.zip') as base:
        seen = set()
        for member in sorted(base.namelist()):
            if member in seen:
                raise ValueError('Duplicate base-library archive member: ' + member)
            seen.add(member)
            name = _member_module(member)
            item = {'name': name, 'container': 'base_library.zip', 'archive_member': member,
                    'embedded_sha256': hashlib.sha256(base.read(member)).hexdigest()}
            embedded_modules.append(item)
            origins.attach(item, source_modules.get(name))
    bootloaders = []
    for values in exe:
        if not isinstance(values, list):
            continue
        for name, source, kind in _triples(values):
            if kind == 'EXECUTABLE' and '/PyInstaller/bootloader/' in source:
                item = {'name': 'bootloader:' + name, 'container': 'executable'}
                origins.attach(item, source)
                bootloaders.append(item)
    native_packages = origins.finish_native()
    # The copied distro .egg-info files have no RECORD/wheel. Preserve their
    # byte-verified native provenance without calling build-only pycairo shipped.
    for info in distributions.values():
        if info['name'] not in ('pygobject', 'pycairo'):
            continue
        original = NATIVE_SITE / Path(info['metadata_path']).name
        if original.is_file() and _hash(original) == info['metadata_sha256']:
            owners = _dpkg_owners([str(original)])
            if len(owners.get(str(original), ())) == 1:
                owner = next(iter(owners[str(original)]))
                native = _dpkg_packages({owner})[owner]
                info.update(origin='native-package-metadata-copy',
                            native_origin={key: value for key, value in native.items() if key != 'files'},
                            original_metadata_path=str(original))
    for info in distributions.values():
        _native_bootstrap_origin(info, site_packages)
        info['files'] = sorted(set(info['files']))
        if info.get('metadata_matches_wheel') is False:
            origins.unresolved.append({'item': info['id'], 'reason': 'Installed distribution metadata differs from pinned wheel metadata'})
        if info.get('license_files_match_wheel') is False:
            origins.unresolved.append({'item': info['id'], 'reason': 'Installed licence or attribution files differ from pinned wheel members'})
        if info['origin'] == 'installed-metadata-only' and info['scope'] == 'build':
            origins.unresolved.append({'item': info['id'], 'reason': 'Build distribution has no pinned local wheel origin'})
    inputs = []
    for path in sorted(build_dir.glob('*-00.toc')):
        inputs.append({'path': str(path), 'sha256': _hash(path)})
    if lock_path.is_file():
        inputs.append({'path': str(lock_path.resolve()), 'sha256': _hash(lock_path)})
    if any(dist['origin'] == 'bundled-locked-wheel' for dist in distributions.values()):
        inputs.append({'path': str(media_lock_path.resolve()), 'sha256': _hash(media_lock_path)})
    return {'schema_version': 1,
            'claims': {'license_clearance': False, 'completeness': 'unresolved' if origins.unresolved else 'complete',
                       'coverage': 'Observed shipped bytes and local build origins; licence applicability and external runtime are separate'},
            'executable_sha256': _hash(executable), 'inputs': inputs, 'payload': payload,
            'embedded_modules': embedded_modules, 'runtime_scripts': runtime_scripts,
            'bootloaders': bootloaders, 'distributions': sorted(distributions.values(), key=lambda value: value['id']),
            'native_packages': native_packages, 'unresolved': origins.unresolved}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--build-dir', required=True, type=Path)
    parser.add_argument('--bundle', required=True, type=Path)
    parser.add_argument('--site-packages', type=Path)
    parser.add_argument('--venv', type=Path)
    parser.add_argument('--wheels-dir', type=Path)
    parser.add_argument('--artifact-roots', nargs=2, metavar=('BUILD', 'SOURCE'), type=Path)
    parser.add_argument('--output', required=True, type=Path)
    args = parser.parse_args()
    site = args.site_packages
    if site is None:
        if args.venv is None:
            parser.error('--site-packages or --venv is required')
        matches = list(args.venv.glob('lib/python*/site-packages'))
        if len(matches) != 1:
            parser.error('Venv must contain exactly one site-packages directory')
        site = matches[0]
    result = create_inventory(args.build_dir, args.bundle, site, wheels_dir=args.wheels_dir)
    if args.artifact_roots:
        from inventory_binding import PORTABLE_MEDIA_SCHEME

        result['artifact_binding_scheme'] = PORTABLE_MEDIA_SCHEME
        build, source = (str(root.resolve(strict=True)) for root in args.artifact_roots)
        result['artifact_binding_roots'] = {'build': build, 'source': source}
    if args.output.exists():
        parser.error('Refusing to overwrite an existing inventory')
    args.output.parent.mkdir(parents=True, exist_ok=True)
    with args.output.open('x', encoding='utf-8') as stream:
        json.dump(result, stream, indent=2, sort_keys=True)
        stream.write('\n')
    print(json.dumps({'output': str(args.output), 'payload_files': len(result['payload']),
                      'embedded_modules': len(result['embedded_modules']),
                      'runtime_scripts': len(result['runtime_scripts']),
                      'distributions': len(result['distributions']),
                      'native_packages': len(result['native_packages']),
                      'unresolved': len(result['unresolved'])}))


if __name__ == '__main__':
    main()
