"""Offline official-schema validation using the isolated audit-tool lock."""
import argparse
import hashlib
import json
from pathlib import Path

from jsonschema import Draft7Validator
from referencing import Registry, Resource


def validate(bom_path, schema_dir, origins_path):
    registry = Registry()
    origins = json.loads(Path(origins_path).read_text())
    for record in origins:
        name = record['url'].rsplit('/', 1)[1]
        path = Path(schema_dir) / name
        data = path.read_bytes()
        if hashlib.sha256(data).hexdigest() != record['sha256']:
            raise ValueError('Schema differs from recorded official input')
        schema = json.loads(data)
        resource = Resource.from_contents(schema)
        for uri in (schema.get('$id'), 'http://cyclonedx.org/schema/' + name,
                    'https://cyclonedx.org/schema/' + name):
            if uri:
                registry = registry.with_resource(uri, resource)
    schema = json.loads((Path(schema_dir) / 'bom-1.6.schema.json').read_text())
    bom = json.loads(Path(bom_path).read_text())
    Draft7Validator(schema, registry=registry, format_checker=Draft7Validator.FORMAT_CHECKER).validate(bom)
    refs = {component['bom-ref'] for component in bom['components']}
    if len(refs) != len(bom['components']):
        raise ValueError('Duplicate component references')
    refs.add(bom['metadata']['component']['bom-ref'])
    for dependency in bom.get('dependencies', []):
        if dependency['ref'] not in refs or not set(dependency.get('dependsOn', [])).issubset(refs):
            raise ValueError('Dangling component reference')
    return {'schema': 'CycloneDX 1.6', 'schema_valid': True,
            'component_references_valid': True, 'components': len(bom['components']),
            'sbom_sha256': hashlib.sha256(Path(bom_path).read_bytes()).hexdigest(),
            'license_clearance': False}


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--bom', type=Path, required=True)
    parser.add_argument('--schema-dir', type=Path, required=True)
    parser.add_argument('--origins', type=Path, required=True)
    parser.add_argument('--result', type=Path)
    args = parser.parse_args()
    result = validate(args.bom, args.schema_dir, args.origins)
    if args.result:
        args.result.write_text(json.dumps(result, indent=2) + '\n')
    print(json.dumps(result, indent=2))
