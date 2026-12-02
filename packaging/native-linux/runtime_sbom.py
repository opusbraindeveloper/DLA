"""CycloneDX view of observed external executable mappings, not all runtime inputs."""
import argparse
import hashlib
import json
from pathlib import Path


def ref(kind, value):
    return kind + ':' + hashlib.sha256(value.encode()).hexdigest()[:24]


def properties(**values):
    return [{'name': 'dla:' + name, 'value': str(value)} for name, value in values.items()]


def generate(snapshot, snapshot_sha256, application_sha256):
    components, dependencies, package_refs = [], [], {}
    root = 'application:dla-runtime-observation'
    for package in snapshot['packages']:
        ident = package['id']
        if ident in package_refs:
            raise ValueError('Duplicate runtime package identity')
        package_refs[ident] = ref('native-runtime', ident)
        components.append({'type': 'library', 'bom-ref': package_refs[ident],
                           'name': package['name'], 'version': package['version'],
                           'properties': properties(role='external observed runtime',
                               source_name=package.get('source_name', ''),
                               source_version=package.get('source_version', ''),
                               copyright_path=package.get('copyright_path', ''),
                               copyright_sha256=package.get('copyright_sha256', ''),
                               license_clearance='not asserted')})
    observed = []
    paths = set()
    for item in snapshot['files']:
        if item['scope'] != 'external':
            continue
        path = item['path']
        if path in paths:
            raise ValueError('Duplicate runtime file path')
        paths.add(path)
        ident = ref('runtime-file', path)
        components.append({'type': 'file', 'bom-ref': ident, 'name': path,
                           'hashes': [{'alg': 'SHA-256', 'content': item['sha256']}],
                           'properties': properties(role='external observed executable mapping',
                                                    device=item['device'], inode=item['inode'])})
        owners = item['packages']
        if not set(owners).issubset(package_refs):
            raise ValueError('Runtime file references unknown package')
        dependencies.append({'ref': ident, 'dependsOn': sorted(package_refs[p] for p in owners)})
        observed.append(ident)
    dependencies.append({'ref': root, 'dependsOn': sorted(observed)})
    return {'bomFormat': 'CycloneDX', 'specVersion': '1.6', 'version': 1,
            'metadata': {'component': {'type': 'application', 'bom-ref': root,
                                       'name': 'DLA observed external runtime',
                                       'hashes': [{'alg': 'SHA-256', 'content': application_sha256}]},
                         'properties': properties(snapshot_sha256=snapshot_sha256,
                             scope=snapshot.get('workflow',
                                 'Executable file mappings observed during one owned desktop preferences workflow'),
                             complete_runtime_inventory='false', future_flows_certified='false',
                             includes_bundled_components='false', includes_resources_plugins_not_loaded='false',
                             limitations=json.dumps(snapshot.get('limitations', []), sort_keys=True),
                             license_clearance='false')},
            'components': components, 'dependencies': dependencies}


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('--snapshot', type=Path, required=True)
    p.add_argument('--binary', type=Path, required=True)
    p.add_argument('--output', type=Path, required=True)
    args = p.parse_args()
    data = args.snapshot.read_bytes()
    bom = generate(json.loads(data), hashlib.sha256(data).hexdigest(),
                   hashlib.sha256(args.binary.read_bytes()).hexdigest())
    with args.output.open('x') as stream:
        stream.write(json.dumps(bom, indent=2) + '\n')
    print(json.dumps({'components': len(bom['components']), 'complete_runtime_inventory': False}))


if __name__ == '__main__':
    main()
