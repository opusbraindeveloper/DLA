"""Audit reachable Git objects for configured private paths and credential shapes."""
import argparse
from collections import Counter
import json
from pathlib import Path
import re
import subprocess
from tempfile import TemporaryFile

from .audit_candidate_content import BLOCK, MAX_BYTES, MAX_MEMBERS, ContentAudit


def scan_history(repo, revision, prefixes):
    git = ['git', '-C', str(repo), '--no-replace-objects']
    if subprocess.check_output([*git, 'rev-parse', '--is-shallow-repository'], text=True).strip() != 'false':
        raise ValueError('Git history is shallow')
    commit = subprocess.check_output(
        [*git, 'rev-parse', '--verify', '--end-of-options', revision + '^{commit}'],
        text=True, stderr=subprocess.DEVNULL).strip()
    ids = subprocess.check_output(
        [*git, 'rev-list', '--objects', '--no-object-names', commit], stderr=subprocess.DEVNULL).splitlines()
    if not 1 <= len(ids) <= MAX_MEMBERS:
        raise ValueError('Git history exceeds the supported object count')
    audit = ContentAudit(prefixes)
    kinds = Counter()
    matches = {kind: Counter() for kind in ('blob', 'commit', 'tag', 'tree')}
    total = 0
    # The private input spool allows Git to stream batch output without blocking
    # on a full request pipe. Object IDs and their contents are never printed.
    with TemporaryFile(mode='w+b') as requests:
        requests.write(b'\n'.join(ids) + b'\n')
        requests.seek(0)
        with subprocess.Popen([*git, 'cat-file', '--batch'], stdin=requests,
                              stdout=subprocess.PIPE, stderr=subprocess.DEVNULL) as command:
            try:
                for expected in ids:
                    header = command.stdout.readline(129)
                    match = re.fullmatch(rb'([a-f0-9]{40}|[a-f0-9]{64}) (blob|commit|tag|tree) ([0-9]{1,13})\n', header)
                    if match is None or match[1] != expected:
                        raise ValueError('Unexpected or absent Git object')
                    kind, size = match[2].decode(), int(match[3])
                    total += size
                    if total > MAX_BYTES:
                        raise ValueError('Git history exceeds the supported byte count')
                    labels = set()
                    remaining = size
                    tail = b''
                    while remaining:
                        chunk = command.stdout.read(min(remaining, BLOCK))
                        if not chunk:
                            raise ValueError('Incomplete Git object')
                        data = tail + chunk
                        labels.update(audit.labels(data))
                        tail = data[-audit.overlap:]
                        remaining -= len(chunk)
                    if command.stdout.read(1) != b'\n':
                        raise ValueError('Unexpected Git object framing')
                    kinds[kind] += 1
                    matches[kind].update(labels)
                if command.stdout.read(1) or command.wait():
                    raise ValueError('Git object stream failed')
            except BaseException:
                if command.poll() is None:
                    command.kill()
                raise
    return {'source_commit': commit, 'objects_scanned_by_type': dict(sorted(kinds.items())),
            'object_bytes_scanned': total, 'matching_objects_by_type_and_pattern': {
                kind: dict(sorted(counts.items())) for kind, counts in matches.items() if counts},
            'archive_payloads_expanded': False, 'image_ocr_run': False, 'full_clearance': False}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--repo', type=Path, default=Path.cwd())
    parser.add_argument('--commit', required=True)
    parser.add_argument('--private-path-prefix', action='append', required=True)
    args = parser.parse_args()
    try:
        receipt = scan_history(args.repo, args.commit, args.private_path_prefix)
    except (ValueError, OSError, subprocess.CalledProcessError) as error:
        parser.exit(1, f'Git history audit failed ({type(error).__name__})\n')
    print(json.dumps(receipt, indent=2, sort_keys=True))


if __name__ == '__main__':
    main()
