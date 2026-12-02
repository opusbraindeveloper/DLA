"""Build the private browser runtime from the checksummed Linux test archive."""
import argparse
import gzip
from hashlib import file_digest
import json
from pathlib import Path, PurePosixPath
import tarfile


COMPONENTS = {'chromium', 'node', 'nss', 'playwright'}
REQUIRED_FILES = {'node', 'chromium/chrome-headless-shell', 'playwright/package.json'}


def sha(path):
    with path.open('rb') as stream:
        return file_digest(stream, 'sha256').hexdigest()


def prepare(source, expected, output):
    digest = sha(source)
    if digest != expected:
        raise ValueError('Browser test archive checksum did not match')
    files = set()
    with tarfile.open(source, 'r:') as original, output.open('xb') as target, \
            gzip.GzipFile(filename='', mode='wb', fileobj=target, mtime=0, compresslevel=5) as compressed, \
            tarfile.open(fileobj=compressed, mode='w|') as runtime:
        for member in original:
            name = PurePosixPath(member.name)
            if not name.parts or name.parts[0] not in COMPONENTS:
                continue
            if name.as_posix() == 'playwright/node_modules/.bin/playwright-core' and member.issym():
                continue
            if '..' in name.parts or not (member.isfile() or member.isdir()):
                raise ValueError('Unexpected browser archive member')
            member.name = name.as_posix()
            member.uid = member.gid = 0
            member.uname = member.gname = ''
            member.mode &= 0o777
            member.pax_headers = {}
            if member.isfile():
                files.add(member.name)
            runtime.addfile(member, original.extractfile(member) if member.isfile() else None)
        if not REQUIRED_FILES <= files:
            raise ValueError('Browser test archive is incomplete')
    return {'source_archive_sha256': digest, 'runtime_sha256': sha(output), 'files': len(files),
            'bytes': output.stat().st_size, 'private_trial_only': True}


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('source', type=Path)
    parser.add_argument('source_sha256')
    parser.add_argument('output', type=Path)
    arguments = parser.parse_args()
    print(json.dumps(prepare(arguments.source, arguments.source_sha256, arguments.output), indent=2))
