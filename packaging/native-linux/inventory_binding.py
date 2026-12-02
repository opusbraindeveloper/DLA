"""Derive the portable artifact identity while keeping the full audit inventory."""
from copy import deepcopy
import hashlib
import json
import re
from pathlib import PurePosixPath


SCHEME = 'path-relative-v1'
PORTABLE_MEDIA_SCHEME = 'path-relative-v2'
VARIABLE_BOOTSTRAP_FILES = {
    'generated-bytecode-verified', 'generated-console-wrapper-verified', 'generated-record',
}


def locked_wheel_paths(inventory):
    paths = {}
    for dist in inventory['distributions']:
        if dist.get('origin') != 'bundled-locked-wheel':
            continue
        path = dist.get('wheel_path')
        digest = dist.get('wheel_sha256')
        if (not isinstance(path, str) or not isinstance(digest, str)
                or not re.fullmatch(r'[0-9a-f]{64}', digest) or dist.get('wheel_hash_locked') is not True):
            raise ValueError('Portable wheel binding requires a verified name and hash')
        wheel = PurePosixPath(path)
        if (not wheel.is_absolute() or wheel.as_posix() != path or '..' in wheel.parts
                or not wheel.name.endswith('.whl') or path in paths):
            raise ValueError('Invalid or duplicate portable wheel path')
        shipped = [item for item in inventory['payload'] if item.get('distribution') == dist.get('id')]
        if (len(shipped) != 1 or shipped[0].get('source_path') != path
                or shipped[0].get('source_sha256') != digest or shipped[0].get('sha256') != digest):
            raise ValueError('Portable wheel does not match the shipped payload')
        paths[path] = '${locked-wheel}/' + wheel.name
    return paths


def artifact_inventory(inventory):
    projected = deepcopy(inventory)
    roots = projected.pop('artifact_binding_roots')
    scheme = projected.pop('artifact_binding_scheme', SCHEME)
    if scheme not in {SCHEME, PORTABLE_MEDIA_SCHEME}:
        raise ValueError('Unsupported artifact binding scheme')
    wheels = locked_wheel_paths(projected) if scheme == PORTABLE_MEDIA_SCHEME else {}
    paths = [(roots[key], f'${{{key}}}') for key in ('build', 'source')]
    if any(not isinstance(root, str) or not root.startswith('/') or root == '/'
           or str(PurePosixPath(root)) != root or '..' in PurePosixPath(root).parts
           for root, _ in paths):
        raise ValueError('Artifact binding requires normalized absolute roots')
    build, source = (PurePosixPath(root) for root, _ in paths)
    if build.is_relative_to(source) or source.is_relative_to(build):
        raise ValueError('Artifact binding roots must be separate')

    def relative(value):
        if isinstance(value, str):
            if value in wheels:
                return wheels[value]
            for root, label in paths:
                if value == root or value.startswith(root + '/'):
                    return label + value[len(root):]
        return value

    projected['inventory_binding'] = scheme
    # PyInstaller TOCs contain work paths. The inventory retains their resolved
    # members, including packaged and embedded byte hashes.
    for item in projected['inputs']:
        if item['path'].startswith(roots['build'] + '/') and item['path'].endswith('-00.toc'):
            item.pop('sha256')
    for record in projected['distributions']:
        bootstrap = record.get('native_bootstrap')
        if record.get('origin') == 'native-bootstrap-wheel' and record.get('name') == 'pip' and bootstrap:
            # The local audit retains hashes for the verified generated files.
            # Their contents depend on the venv location and timestamps.
            bootstrap.pop('record_sha256')
            for item in bootstrap['verified_files']:
                if item['kind'] in VARIABLE_BOOTSTRAP_FILES:
                    item.pop('sha256')
                    item.pop('size')

    for section in ('payload', 'embedded_modules', 'runtime_scripts', 'bootloaders'):
        for item in projected[section]:
            for key in ('source_path', 'original_path'):
                if key in item:
                    item[key] = relative(item[key])
    for item in projected['inputs']:
        item['path'] = relative(item['path'])
    for item in projected['distributions']:
        for key in ('metadata_path', 'wheel_path'):
            if key in item:
                item[key] = relative(item[key])
        if 'license_files' in item:
            item['license_files'] = [relative(value) for value in item['license_files']]
        for key in ('license_file_hashes', 'license_file_wheel_hashes'):
            if key in item:
                item[key] = {relative(path): digest for path, digest in item[key].items()}
    return projected


def binding(raw, inventory):
    if 'artifact_binding_roots' not in inventory:
        return {'inventory_sha256': hashlib.sha256(raw).hexdigest()}
    portable = artifact_inventory(inventory)
    encoded = json.dumps(portable, sort_keys=True, separators=(',', ':')).encode()
    return {'inventory_sha256': hashlib.sha256(encoded).hexdigest(),
            'inventory_binding': portable['inventory_binding']}
