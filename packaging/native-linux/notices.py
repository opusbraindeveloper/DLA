"""Copy exact third-party texts and emit a bounded-scope CycloneDX inventory.

Input is inventory.py evidence, not a licence clearance. Does not modify the
bundle. Output must be a fresh directory; no source URL or licence is invented.
"""
import argparse
from datetime import datetime, timezone
import hashlib
import io
import json
import os
from pathlib import Path, PurePosixPath
import re
import zipfile

from inventory_binding import binding


def sha(data):
    return hashlib.sha256(data).hexdigest()


def properties(**values):
    return [{'name': 'dla:' + key, 'value': str(value)} for key, value in values.items()]


def component_ref(kind, name):
    return kind + ':' + sha(name.encode())[:24]


def source_date_epoch():
    value = os.environ.get('SOURCE_DATE_EPOCH')
    if value is None:
        return None
    try:
        if not re.fullmatch(r'[0-9]+', value):
            raise ValueError
        return datetime.fromtimestamp(int(value), timezone.utc)
    except (ValueError, OverflowError, OSError):
        raise ValueError('SOURCE_DATE_EPOCH must be a valid non-negative Unix timestamp') from None


def make_bom(inventory, version, notice_map, timestamp):
    components, dependencies = [], []
    shipped = []
    root = 'application:dla'
    for kind, records in (('python', inventory['distributions']), ('native', inventory['native_packages'])):
        for record in records:
            ident = record['id']
            ref = component_ref(kind, ident)
            scope = record.get('scope', 'shipped')
            component = {'type': 'library', 'bom-ref': ref, 'name': record['name'],
                         'version': record['version'], 'scope': 'required' if scope == 'shipped' else 'excluded',
                         'properties': properties(role=scope, origin=kind,
                                                  notice_documents=json.dumps(notice_map.get(ident, [])),
                                                  license_clearance='not asserted')}
            if record.get('source_name'):
                component['properties'] += properties(source_package=record['source_name'],
                                                       source_version=record.get('source_version', ''))
            if record.get('native_origin'):
                component['properties'] += properties(native_build_origin=record['native_origin']['id'],
                                                       source_package=record['native_origin']['source_name'],
                                                       source_version=record['native_origin']['source_version'])
            if record.get('wheel_sha256'):
                component['properties'] += properties(build_wheel_sha256=record['wheel_sha256'])
            if record.get('wheel_build'):
                component['properties'] += properties(wheel_build=record['wheel_build'],
                                                       upstream_wheel_sha256=record['upstream_wheel_sha256'])
            components.append(component)
            if scope == 'shipped':
                shipped.append(ref)
    # All file hashes describe the exact original frozen payload, before notices
    # are added alongside it. Embedded bytecode hashes are separately scoped.
    for kind, records, hash_field in (
            ('payload', inventory['payload'], 'sha256'),
            ('embedded', inventory['embedded_modules'], 'embedded_sha256'),
            ('script', inventory['runtime_scripts'], 'embedded_sha256')):
        for record in records:
            name = record['name']
            location = str(record.get('container', kind)) + '/' + name
            ref = component_ref(kind, location)
            component = {'type': 'file', 'bom-ref': ref, 'name': location,
                         'properties': properties(role='shipped', representation=kind)}
            if record.get(hash_field):
                component['hashes'] = [{'alg': 'SHA-256', 'content': record[hash_field]}]
            if record.get('source_sha256'):
                component['properties'] += properties(source_sha256=record['source_sha256'])
            components.append(component)
            shipped.append(ref)
            owner = record.get('distribution') or record.get('package')
            if owner:
                owner_kind = 'python' if record.get('distribution') else 'native'
                dependencies.append({'ref': ref, 'dependsOn': [component_ref(owner_kind, owner)]})
    refs = {component['bom-ref'] for component in components}
    if len(refs) != len(components):
        raise ValueError('Duplicate component reference')
    if any(ref not in refs for dep in dependencies for ref in dep['dependsOn']):
        raise ValueError('Dependency references missing component')
    dependencies.append({'ref': root, 'dependsOn': sorted(set(shipped))})
    return {'bomFormat': 'CycloneDX', 'specVersion': '1.6', 'version': 1,
            'metadata': {'timestamp': timestamp.isoformat(),
                         'lifecycles': [{'phase': 'post-build'}],
                         'component': {'type': 'application', 'bom-ref': root, 'name': 'DLA',
                                       'version': version,
                                       'licenses': [{'license': {'id': 'MIT'}}],
                                       'properties': properties(license_scope='original DLA material; dependencies retain separate terms'),
                                       'hashes': [{'alg': 'SHA-256', 'content': inventory['executable_sha256']}]}},
            'components': components, 'dependencies': dependencies,
            'properties': properties(coverage='frozen payload and embedded Python; declared build inputs; not a complete operating-system runtime inventory',
                                     legal_clearance='not asserted',
                                     unresolved_inventory_items=len(inventory.get('unresolved', [])),
                                     inventory_completeness=inventory['claims']['completeness'])}


def generate(inventory_path, output, version, common_root=Path('/usr/share/common-licenses'),
             application_license=None, *, runtime_only=False):
    timestamp = source_date_epoch() or datetime.now(timezone.utc)
    raw = Path(inventory_path).read_bytes()
    inventory = json.loads(raw)
    if inventory.get('schema_version') != 1:
        raise ValueError('Unsupported inventory schema')
    application_license = Path(application_license or Path(__file__).resolve().parents[2] / 'LICENSE')
    application_license_raw = application_license.read_bytes()
    output = Path(output)
    output.mkdir(parents=True, exist_ok=False)
    texts = output / 'texts'
    texts.mkdir()
    copied, notice_map, missing = {}, {}, []

    def add_text(data, name, expected, owner, label):
        digest = sha(data)
        if not expected or digest != expected:
            raise ValueError('Notice input changed since inventory: ' + label)
        basename = re.sub(r'[^A-Za-z0-9_.-]', '_', name)
        relative = f'texts/{digest}-{basename}.txt'
        if relative not in copied:
            (output / relative).write_bytes(data)
            copied[relative] = {'sha256': digest, 'bytes': len(data), 'source_label': label}
        notice_map.setdefault(owner, []).append(relative)
        return data.decode('utf-8', errors='replace')

    def copy_text(path, expected, owner, label):
        path = Path(path)
        return add_text(path.read_bytes(), path.name, expected, owner, label)

    runtime_owners = {record.get('distribution')
                      for group in ('payload', 'runtime_scripts') for record in inventory[group]}
    distributions = [
        dist for dist in inventory['distributions']
        if not runtime_only or dist.get('scope') != 'build'
        or dist.get('files') or dist['id'] in runtime_owners
    ]
    for dist in distributions:
        for filename in dist.get('license_files', []):
            copy_text(filename, dist['license_file_hashes'].get(filename), dist['id'],
                      dist['id'] + '/' + Path(filename).name)
        if dist.get('wheel_license_files'):
            with Path(dist['wheel_path']).open('rb') as stream:
                raw_wheel = stream.read(4 * 1024 * 1024 + 1)
            if len(raw_wheel) > 4 * 1024 * 1024 or sha(raw_wheel) != dist['wheel_sha256']:
                raise ValueError('Notice wheel changed since inventory: ' + dist['id'])
            with zipfile.ZipFile(io.BytesIO(raw_wheel)) as wheel:
                for member, expected in dist['wheel_license_files'].items():
                    add_text(wheel.read(member), PurePosixPath(member).name, expected,
                             dist['id'], dist['id'] + '/' + member)
    package_notices = inventory['native_packages'] + [
        {**dist['native_origin'], 'id': dist['id']} for dist in distributions
        if dist.get('native_origin')]
    for package in package_notices:
        path = package.get('copyright_path')
        if not path:
            missing.append({'component': package['id'], 'reason': 'native copyright document unavailable'})
            continue
        content = copy_text(path, package.get('copyright_sha256'), package['id'],
                            package['id'] + '/copyright')
        names = sorted({name.rstrip('.') for name in re.findall(
            r'/usr/share/common-licenses/([A-Za-z0-9][A-Za-z0-9.+-]*)', content)})
        for name in names:
            common = Path(common_root) / name
            if not common.is_file():
                missing.append({'component': package['id'], 'reason': 'referenced common licence unavailable', 'name': name})
                continue
            copy_text(common, sha(common.read_bytes()), package['id'], 'common-licenses/' + name)
    # Preserve the actual PyInstaller script copyright headers and source terms,
    # rather than assuming the bootloader exception also covers runtime hooks.
    for script in inventory['runtime_scripts']:
        if str(script.get('distribution', '')).lower().startswith('pyinstaller@'):
            copy_text(script['source_path'], script['source_sha256'], script['distribution'],
                      script['distribution'] + '/runtime-source/' + script['name'])
    notice_map = {key: sorted(set(value)) for key, value in notice_map.items()}
    index = {'schema_version': 1, **binding(raw, inventory),
             'original_executable_sha256': inventory['executable_sha256'],
             'application_license_id': 'MIT',
             'application_license_sha256': sha(application_license_raw),
             'license_clearance': False, 'components': notice_map, 'texts': copied,
             'missing_documents': missing,
             'unresolved_inventory_items': [
                 {key: value for key, value in item.items() if key in ('item', 'reason', 'owners')}
                 for item in inventory.get('unresolved', [])]}
    (output / 'index.json').write_text(json.dumps(index, indent=2) + '\n')
    bom = make_bom(inventory, version, notice_map, timestamp)
    (output / 'sbom.cdx.json').write_text(json.dumps(bom, indent=2) + '\n')
    lines = ['# Third-party notices for the private DLA candidate', '',
             'These exact texts accompany the inventoried frozen payload. They do not',
             'relicense third-party components or establish complete release clearance.',
             'Source/replacement obligations and file-level native licence mapping remain',
             'separate acceptance requirements. The native distribution runtime is external.', '',
             'The SBOM describes the original payload and embedded Python before this',
             'notice directory was added. Its application hash identifies the executable.', '',
             '| Component | Role | Included documents |', '|---|---|---|']
    for record in distributions + inventory['native_packages']:
        links = ', '.join(f'[{Path(path).name.split("-", 1)[1]}]({path})' for path in notice_map.get(record['id'], []))
        lines.append(f'| {record["id"]} | {record.get("scope", "shipped")} | {links or "See native/source mapping; no direct text recorded"} |')
    lines += ['', 'Inventory exceptions: ' + str(len(inventory.get('unresolved', []))),
              'Missing referenced documents: ' + str(len(missing)), '',
              'See index.json for exact text hashes and sbom.cdx.json for component evidence.', '']
    (output / 'README.md').write_text('\n'.join(lines))
    return {'texts': len(copied), 'components_with_texts': len(notice_map),
            'bom_components': len(bom['components']), 'missing_documents': len(missing),
            'application_license_id': 'MIT',
            'application_license_sha256': sha(application_license_raw),
            'license_clearance': False}


def verify_for_bundle(notices, bundle, expected_version=None, inventory_path=None,
                      application_license_path=None):
    """Reject stale/tampered notices or a payload different from the SBOM.

    ``expected_version`` binds a package label to the already inventoried SBOM.
    Callers that create a versioned artifact must supply it; read-only bundle
    checks may omit it for compatibility with retained evidence. Artifact
    creation must also supply ``inventory_path`` so the notices cannot stand in
    for the original provenance record.
    """
    notices, bundle = Path(notices), Path(bundle)
    index = json.loads((notices / 'index.json').read_text())
    bom = json.loads((notices / 'sbom.cdx.json').read_text())
    executable_hash = sha((bundle / 'dla-native-poc').read_bytes())
    if index['original_executable_sha256'] != executable_hash:
        raise ValueError('Notices describe a different executable')
    if bom['metadata']['component']['hashes'] != [{'alg': 'SHA-256', 'content': executable_hash}]:
        raise ValueError('SBOM describes a different executable')
    if bom['metadata']['component'].get('licenses') != [{'license': {'id': 'MIT'}}]:
        raise ValueError('Application licence decision differs from MIT')
    application_license_hash = None
    if application_license_path is not None:
        if index.get('application_license_id') != 'MIT':
            raise ValueError('Application licence decision differs from MIT')
        application_license_hash = sha(Path(application_license_path).read_bytes())
        if index.get('application_license_sha256') != application_license_hash:
            raise ValueError('Application licence text differs from notices')
    sbom_version = bom['metadata']['component'].get('version')
    if expected_version is not None and sbom_version != expected_version:
        raise ValueError('SBOM application version differs from package version')
    bound_inventory = {key: index[key] for key in ('inventory_sha256', 'inventory_binding') if key in index}
    inventory_payload = None
    if inventory_path is not None:
        inventory_raw = Path(inventory_path).read_bytes()
        inventory = json.loads(inventory_raw)
        if inventory.get('schema_version') != 1:
            raise ValueError('Unsupported inventory schema')
        if bound_inventory != binding(inventory_raw, inventory):
            raise ValueError('Notices describe a different inventory')
        if inventory.get('executable_sha256') != executable_hash:
            raise ValueError('Inventory describes a different executable')
        if inventory.get('claims', {}).get('completeness') != 'complete' or inventory.get('unresolved'):
            raise ValueError('Payload inventory has unresolved provenance items')

        inventory_payload = {}
        records = inventory.get('payload')
        if not isinstance(records, list) or not records:
            raise ValueError('Inventory payload is missing')
        for record in records:
            if not isinstance(record, dict):
                raise ValueError('Invalid inventory payload record')
            name, digest = record.get('name'), record.get('sha256')
            if (not isinstance(name, str) or not name or name == '.' or '\\' in name
                    or PurePosixPath(name).is_absolute()
                    or any(part in ('', '.', '..') for part in name.split('/'))
                    or name in inventory_payload):
                raise ValueError('Invalid or duplicate inventory payload path')
            if not isinstance(digest, str) or not re.fullmatch(r'[0-9a-f]{64}', digest):
                raise ValueError('Invalid inventory payload hash')
            inventory_payload[name] = digest

    def checked_path(root, relative):
        path = PurePosixPath(relative)
        if path.is_absolute() or '..' in path.parts or '\\' in relative:
            raise ValueError('Unsafe manifest path')
        target = root.joinpath(*path.parts)
        if target.is_symlink() or not target.is_file() or not target.resolve().is_relative_to(root.resolve()):
            raise ValueError('Missing, linked or escaping manifest file')
        return target

    for name, record in index['texts'].items():
        path = checked_path(notices, name)
        if sha(path.read_bytes()) != record['sha256'] or path.stat().st_size != record['bytes']:
            raise ValueError('Notice text changed')
    for name in ('index.json', 'sbom.cdx.json', 'README.md'):
        checked_path(notices, name)
    notice_files = {path.relative_to(notices).as_posix() for path in notices.rglob('*')
                    if path.is_file() or path.is_symlink()}
    if notice_files != set(index['texts']) | {'index.json', 'sbom.cdx.json', 'README.md'}:
        raise ValueError('Unlisted notice artifact')
    sbom_payload = {}
    components = bom.get('components')
    if not isinstance(components, list):
        raise ValueError('SBOM components are invalid')
    for component in components:
        if not isinstance(component, dict):
            raise ValueError('SBOM component is invalid')
        properties = component.get('properties', [])
        if (not isinstance(properties, list)
                or any(not isinstance(item, dict) or 'name' not in item or 'value' not in item
                       for item in properties)):
            raise ValueError('SBOM component properties are invalid')
        props = {item['name']: item['value'] for item in properties}
        if props.get('dla:representation') != 'payload':
            continue
        location = component.get('name')
        if not isinstance(location, str) or not location.startswith('payload/'):
            raise ValueError('Invalid payload location')
        name = location[len('payload/'):]
        if (not name or name == '.' or '\\' in name or PurePosixPath(name).is_absolute()
                or any(part in ('', '.', '..') for part in name.split('/'))):
            raise ValueError('Invalid SBOM payload path')
        if name in sbom_payload:
            raise ValueError('Duplicate payload location')
        hashes = component.get('hashes')
        hash_record = hashes[0] if isinstance(hashes, list) and len(hashes) == 1 else None
        if (not isinstance(hashes, list) or len(hashes) != 1
                or not isinstance(hash_record, dict)
                or hash_record.get('alg') != 'SHA-256'
                or not isinstance(hash_record.get('content'), str)
                or not re.fullmatch(r'[0-9a-f]{64}', hash_record['content'])):
            raise ValueError('Invalid SBOM payload hash')
        sbom_payload[name] = hash_record['content']

    if not sbom_payload:
        raise ValueError('SBOM payload is missing')
    if inventory_payload is not None:
        if set(inventory_payload) != set(sbom_payload):
            raise ValueError('SBOM payload paths differ from inventory')
        if inventory_payload != sbom_payload:
            raise ValueError('SBOM payload hashes differ from inventory')

    actual = {path.relative_to(bundle).as_posix() for path in bundle.rglob('*')
              if path.is_file() or path.is_symlink()}
    if actual != set(sbom_payload):
        raise ValueError('Bundle payload paths differ from SBOM')
    for name, digest in sbom_payload.items():
        path = checked_path(bundle, name)
        if sha(path.read_bytes()) != digest:
            raise ValueError('Bundle payload hash differs from SBOM')
    if index.get('missing_documents'):
        raise ValueError('Referenced licence documents are missing')
    if index.get('unresolved_inventory_items'):
        raise ValueError('Payload inventory has unresolved provenance items')
    if not (notices / 'README.md').is_file():
        raise ValueError('Readable notice index is missing')
    return {'payload_files': len(sbom_payload), 'texts_verified': len(index['texts']),
            'executable_sha256': executable_hash, 'application_version': sbom_version,
            **bound_inventory,
            'application_license_id': 'MIT',
            'application_license_sha256': application_license_hash or index.get('application_license_sha256'),
            'license_clearance': False}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--inventory', type=Path, required=True)
    parser.add_argument('--output', type=Path, required=True)
    parser.add_argument('--version', required=True)
    parser.add_argument('--runtime-only', action='store_true',
                        help='Keep build-only notices outside the runtime package')
    parser.add_argument('--application-license', type=Path,
                        default=Path(__file__).resolve().parents[2] / 'LICENSE')
    args = parser.parse_args()
    print(json.dumps(generate(args.inventory, args.output, args.version,
                              application_license=args.application_license,
                              runtime_only=args.runtime_only), indent=2))


if __name__ == '__main__':
    main()
