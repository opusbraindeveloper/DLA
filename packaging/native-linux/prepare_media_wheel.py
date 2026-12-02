"""Derive the pinned DLA media wheels from their exact upstream input."""
import argparse
import ast
import base64
import csv
import hashlib
import io
import json
from pathlib import Path
import re
import textwrap
import zipfile


UPSTREAM_SHA256 = 'a05c5b5d8562f7e8a62f5334348b406af4930d56d3a65f8021d14af0e22339ae'
VERSION = '2026.10.26'
BUILD = '1dla'
FILENAME = f'yt_dlp-{VERSION}-{BUILD}-py3-none-any.whl'
YOUTUBE_BUILD = '2dla'
YOUTUBE_FILENAME = f'yt_dlp-{VERSION}-{YOUTUBE_BUILD}-py3-none-any.whl'
DIST = f'yt_dlp-{VERSION}.dist-info/'
EXTRACTOR = 'yt_dlp/extractor/'
REMOVED = {'cybrary', 'googledrive', 'stacommu', 'wrestleuniverse'}
KEY_SHAPE = re.compile(rb'(?<![A-Za-z0-9_-])AIza[A-Za-z0-9_-]{35}(?![A-Za-z0-9_-])')
YOUTUBE_HELPERS = {
    '__init__.py', '_extractors.py', 'common.py', 'commonprotocols.py',
    'extractors.py', 'generic.py',
    # These are imported by yt-dlp's shared entry points and downloader registry.
    'adobepass.py', 'afreecatv.py', 'openload.py',
}


def edit_eager(raw):
    source = raw.decode()
    imports = [node for node in ast.parse(source).body
               if isinstance(node, ast.ImportFrom) and node.level == 1 and node.module in REMOVED]
    if {node.module for node in imports} != REMOVED:
        raise ValueError('Unexpected eager extractor registry')
    lines = source.splitlines(keepends=True)
    for node in reversed(imports):
        del lines[node.lineno - 1:node.end_lineno]
    return ''.join(lines).encode()


def edit_lazy(raw):
    source = raw.decode()
    tree = ast.parse(source)
    removed_classes = []
    for node in tree.body:
        if isinstance(node, ast.ClassDef):
            for entry in node.body:
                if (isinstance(entry, ast.Assign) and len(entry.targets) == 1
                        and isinstance(entry.targets[0], ast.Name) and entry.targets[0].id == '_module'
                        and isinstance(entry.value, ast.Constant)
                        and entry.value.value in {f'yt_dlp.extractor.{name}' for name in REMOVED}):
                    removed_classes.append(node)
    if not removed_classes:
        raise ValueError('No excluded lazy classes found')
    names = {node.name for node in removed_classes}
    registry, = (node for node in tree.body if isinstance(node, ast.Assign)
                 and any(isinstance(target, ast.Name) and target.id == '_CLASS_LOOKUP' for target in node.targets))
    keys = [ast.literal_eval(node) for node in registry.value.keys]
    values = registry.value.values
    if any(not isinstance(node, ast.Name) or node.id != key for key, node in zip(keys, values, strict=True)):
        raise ValueError('Unexpected lazy extractor registry')
    remaining = [name for name in keys if name not in names]
    body = textwrap.indent(''.join(f'{name!r}: {name},\n' for name in remaining), '    ')
    lines = source.splitlines(keepends=True)
    lines[registry.lineno - 1:registry.end_lineno] = ['_CLASS_LOOKUP = {\n', body, '}\n']
    for node in reversed(removed_classes):
        del lines[node.lineno - 1:node.end_lineno]
    output = ''.join(lines)
    if any(isinstance(node, ast.Name) and node.id in names for node in ast.walk(ast.parse(output))):
        raise ValueError('Excluded extractor is still referenced by the lazy registry')
    return output.encode()


def prune_legacy(members):
    removed_paths = {EXTRACTOR + name + '.py' for name in REMOVED}
    if {name for name, raw in members.items() if KEY_SHAPE.search(raw)} != removed_paths:
        raise ValueError('Unexpected key-shaped strings in pinned wheel')
    for name in removed_paths:
        del members[name]
    eager, lazy = EXTRACTOR + '_extractors.py', EXTRACTOR + 'lazy_extractors.py'
    members[eager] = edit_eager(members[eager])
    members[lazy] = edit_lazy(members[lazy])
    return {
        'upstream_version': VERSION, 'upstream_sha256': UPSTREAM_SHA256,
        'removed_modules': sorted(removed_paths), 'updated_registries': [eager, lazy],
    }


def prune_youtube(members):
    eager = EXTRACTOR + '_extractors.py'
    modules = {'commonprotocols', 'generic', 'youtube'}
    imports = [node for node in ast.parse(members[eager]).body
               if isinstance(node, ast.ImportFrom) and node.level == 1 and node.module in modules]
    if {node.module for node in imports} != modules:
        raise ValueError('Unexpected YouTube extractor registry')
    removed = [name for name in members if name.startswith(EXTRACTOR)
               and not name.startswith(EXTRACTOR + 'youtube/')
               and name[len(EXTRACTOR):] not in YOUTUBE_HELPERS]
    for name in removed:
        del members[name]
    members[eager] = ('\n'.join(map(ast.unparse, imports)) + '\n').encode()
    if any(KEY_SHAPE.search(raw) for raw in members.values()):
        raise ValueError('Unexpected key-shaped string in the YouTube wheel')
    return {
        'upstream_version': VERSION, 'upstream_sha256': UPSTREAM_SHA256,
        'removed_extractor_files': len(removed), 'updated_registries': [eager],
        'retained_registry_modules': sorted(modules),
    }


def prepare(upstream, output):
    with upstream.open('rb') as stream:
        original = stream.read(4 * 1024 * 1024 + 1)
    if hashlib.sha256(original).hexdigest() != UPSTREAM_SHA256:
        raise ValueError('Upstream wheel differs from the pinned input')
    if output.name not in (FILENAME, YOUTUBE_FILENAME):
        raise ValueError('Unexpected derived wheel filename')
    with zipfile.ZipFile(io.BytesIO(original)) as archive:
        members = {entry.filename: archive.read(entry) for entry in archive.infolist() if not entry.is_dir()}
    if output.name == YOUTUBE_FILENAME:
        build, derivation = YOUTUBE_BUILD, prune_youtube(members)
    else:
        build, derivation = BUILD, prune_legacy(members)
    members[DIST + 'WHEEL'] += f'Build: {build}\n'.encode()
    members[DIST + 'dla-derivation.json'] = (json.dumps(derivation, indent=2) + '\n').encode()
    record = DIST + 'RECORD'
    del members[record]
    lines = io.StringIO(newline='')
    writer = csv.writer(lines, lineterminator='\n')
    for name, raw in sorted(members.items()):
        digest = base64.urlsafe_b64encode(hashlib.sha256(raw).digest()).decode().rstrip('=')
        writer.writerow((name, 'sha256=' + digest, len(raw)))
    writer.writerow((record, '', ''))
    members[record] = lines.getvalue().encode()
    with zipfile.ZipFile(output, 'x', compression=zipfile.ZIP_DEFLATED, compresslevel=9) as result:
        for name, raw in sorted(members.items()):
            entry = zipfile.ZipInfo(name)
            entry.create_system = 3
            entry.external_attr = 0o100644 << 16
            result.writestr(entry, raw, compress_type=zipfile.ZIP_DEFLATED, compresslevel=9)
    return hashlib.sha256(output.read_bytes()).hexdigest()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('upstream', type=Path)
    parser.add_argument('output', type=Path)
    args = parser.parse_args()
    print(prepare(args.upstream, args.output))


if __name__ == '__main__':
    main()
