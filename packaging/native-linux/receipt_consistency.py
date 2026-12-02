"""Check an unauthenticated build receipt for internal consistency only.

This does not prove that an executable was produced from the named source.  A
coordinated replacement of executable and receipt hashes remains possible and
is reported as an explicit limitation, not as verified build provenance.
"""
import argparse
import hashlib
import json
from pathlib import Path, PurePosixPath
import re
import sys

if __name__ == '__main__':
    sys.dont_write_bytecode = True

from source_snapshot import verify_snapshot


STABLE_SOURCE_FIELDS = ('commit', 'tree', 'files', 'manifest_sha256',
                        'snapshot_exact', 'git_signature_verified')


def _sha(path):
    digest = hashlib.sha256()
    with Path(path).open('rb') as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b''):
            digest.update(chunk)
    return digest.hexdigest()


def _recorded_input_hashes(values):
    if not isinstance(values, dict) or not values:
        raise ValueError('Build receipt lacks packaging input hashes')
    for name, digest in values.items():
        if not isinstance(name, str) or not name or name == '.' or '\\' in name:
            raise ValueError('Invalid recorded packaging input path')
        path = PurePosixPath(name)
        if path.is_absolute() or any(part in ('', '.', '..') for part in name.split('/')):
            raise ValueError('Invalid recorded packaging input path')
        if not isinstance(digest, str) or not re.fullmatch(r'[0-9a-f]{64}', digest):
            raise ValueError('Invalid recorded packaging input hash')
    return len(values)


def verify_receipt_consistency(build_result_path, bundle, source_repository,
                               source_manifest, source_root):
    """Check current inputs against claims in an unauthenticated JSON receipt."""
    build_result_path = Path(build_result_path).resolve(strict=True)
    raw = build_result_path.read_bytes()
    result = json.loads(raw)
    commit = result.get('source_commit')
    if not isinstance(commit, str) or not re.fullmatch(r'[0-9a-f]{40,64}', commit):
        raise ValueError('Build receipt has no exact source commit')
    source_root = Path(source_root).resolve(strict=True)
    recorded_snapshot = result.get('source_snapshot')
    if not isinstance(recorded_snapshot, str) or Path(recorded_snapshot).resolve(strict=True) != source_root:
        raise ValueError('Build receipt names a different source snapshot')
    current_source = verify_snapshot(source_repository, source_manifest,
                                     source_root, commit)
    recorded_source = result.get('source_verification')
    if not isinstance(recorded_source, dict):
        raise ValueError('Build receipt lacks source verification')
    if ({key: recorded_source.get(key) for key in STABLE_SOURCE_FIELDS}
            != {key: current_source.get(key) for key in STABLE_SOURCE_FIELDS}):
        raise ValueError('Build receipt source fields differ from current Git evidence')

    bundle = Path(bundle).resolve(strict=True)
    executable = bundle / 'dla-native-poc'
    if not executable.is_file() or executable.is_symlink():
        raise ValueError('Candidate executable is missing or linked')
    executable_hash = _sha(executable)
    if result.get('executable_sha256') != executable_hash:
        raise ValueError('Build receipt executable hash is inconsistent')
    policy = result.get('bundle_policy')
    if not isinstance(policy, dict) or policy.get('executable_sha256') != executable_hash:
        raise ValueError('Bundle-policy executable hash is inconsistent')
    recorded_inputs = _recorded_input_hashes(result.get('packaging_inputs_sha256'))
    return {'receipt_internally_consistent': True,
            'receipt_sha256': hashlib.sha256(raw).hexdigest(),
            'source_snapshot_matches_explicit_git_root': True,
            'source_commit': commit, 'source_tree': current_source['tree'],
            'executable_sha256': executable_hash,
            'packaging_input_hashes_recorded': recorded_inputs,
            'receipt_authenticated': False,
            'source_to_executable_continuity_verified': False,
            'build_execution_verified': False,
            'reproducibility_verified': False,
            'packaging_inputs_verified': False,
            'git_signature_verified': False,
            'limitation': ('Coordinated executable and receipt/policy hash replacement can remain '
                           'internally consistent; no independent build root was used')}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--build-result', type=Path, required=True)
    parser.add_argument('--bundle', type=Path, required=True)
    parser.add_argument('--source-repository', type=Path, required=True)
    parser.add_argument('--source-manifest', type=Path, required=True)
    parser.add_argument('--source-root', type=Path, required=True)
    args = parser.parse_args()
    result = verify_receipt_consistency(args.build_result, args.bundle,
                                        args.source_repository, args.source_manifest,
                                        args.source_root)
    print(json.dumps(result, indent=2, sort_keys=True))


if __name__ == '__main__':
    main()
