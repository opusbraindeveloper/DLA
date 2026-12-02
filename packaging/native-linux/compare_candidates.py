"""Compare delivered artifacts from two runs of the Linux candidate verifier."""
from __future__ import annotations

import argparse
import json
from pathlib import Path
import re

from package_layout import LEGACY_PACKAGE, PACKAGE
from verify_candidate import sha256


def candidate(root):
    receipt = json.loads((root / 'candidate-verified.json').read_text())
    if not isinstance(receipt, dict) or receipt.get('candidate_verified') is not True:
        raise ValueError('Missing successful candidate verification receipt')
    version = receipt.get('version')
    if not isinstance(version, str) or not re.fullmatch(r'[0-9][0-9A-Za-z.+~-]*', version):
        raise ValueError('Invalid Debian candidate version')
    identity = {'version': version}
    for key in ('source_commit', 'source_tree'):
        value = receipt.get(key)
        if not isinstance(value, str) or not re.fullmatch(r'[a-f0-9]{40}|[a-f0-9]{64}', value):
            raise ValueError(f'Invalid {key}')
        identity[key] = value
    epoch = receipt.get('source_date_epoch')
    if type(epoch) is not int or epoch < 0:
        raise ValueError('Invalid source date epoch')
    identity['source_date_epoch'] = epoch

    package_name = receipt.get('package_name', LEGACY_PACKAGE)
    if package_name not in (PACKAGE, LEGACY_PACKAGE):
        raise ValueError('Unknown Debian package name')
    if 'package_name' in receipt:
        identity['package_name'] = package_name
    package = f'build-a/{package_name}_{version}_amd64.deb'
    companion = f'dla-{version}-component-sources.tar'
    if receipt.get('package') != package or receipt.get('component_source_companion') != companion:
        raise ValueError('Unexpected candidate artifact names')
    sbom = receipt.get('sbom')
    if not isinstance(sbom, dict) or sbom.get('schema_valid') is not True:
        raise ValueError('Missing SBOM validation')
    expected = {
        'debian_package': (package, receipt.get('package_sha256')),
        'component_sources': (companion, receipt.get('component_sources_sha256')),
        'application_source': ('source.tar', receipt.get('source_tar_sha256')),
        'source_manifest': ('source-manifest.json', receipt.get('source_manifest_sha256')),
        'sbom': ('build-a/notices/sbom.cdx.json', sbom.get('sbom_sha256')),
    }
    artifacts = {}
    for name, (relative, digest) in expected.items():
        path = root / relative
        if path.resolve(strict=True) != path or not path.is_file():
            raise ValueError(f'Invalid candidate artifact: {relative}')
        actual = sha256(path)
        if actual != digest:
            raise ValueError(f'Artifact differs from its verification receipt: {relative}')
        artifacts[name] = actual
    return identity, artifacts


def compare(left, right):
    left, right = (root.resolve(strict=True) for root in (left, right))
    if left.samefile(right):
        raise ValueError('Provide two distinct candidate directories')
    left_identity, left_artifacts = candidate(left)
    right_identity, right_artifacts = candidate(right)
    if left_identity != right_identity:
        raise ValueError('Candidates identify different sources, versions or commit dates')
    artifacts = {
        name: {'left_sha256': digest, 'right_sha256': right_artifacts[name],
               'match': digest == right_artifacts[name]}
        for name, digest in left_artifacts.items()
    }
    return {
        'candidate': left_identity,
        'artifact_hashes_match': all(record['match'] for record in artifacts.values()),
        'artifacts': artifacts,
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('left', type=Path)
    parser.add_argument('right', type=Path)
    args = parser.parse_args()
    try:
        result = compare(args.left, args.right)
    except (OSError, RuntimeError, ValueError) as error:
        parser.exit(1, f'{error}\n')
    print(json.dumps(result, indent=2))
    return 0 if result['artifact_hashes_match'] else 1


if __name__ == '__main__':
    raise SystemExit(main())
