"""Assemble a checksummed private Linux gallery browser from upstream inputs."""
import argparse
from base64 import b64encode
import gzip
from hashlib import file_digest, sha256
import json
from pathlib import Path, PurePosixPath
import stat
import tarfile
from zipfile import ZipFile


def digest(path, algorithm='sha256'):
    with path.open('rb') as stream:
        return file_digest(stream, algorithm)


class HashedReader:
    def __init__(self, stream):
        self.stream = stream
        self.checksum = sha256()

    def read(self, size):
        data = self.stream.read(size)
        self.checksum.update(data)
        return data


def assemble(inputs, prior, review, output):
    origins = json.loads((inputs / 'origins.json').read_text())
    chrome = json.loads((inputs / 'chrome.json').read_text())
    prior_inventory = json.loads((review / 'inventario.json').read_text())
    assert digest(prior).hexdigest() == prior_inventory['runtime_sha256']
    node_prefix = 'node-' + origins['node_release'] + '-linux-x64'
    node_sums = {name: checksum for checksum, name in
                 (line.split() for line in (inputs / 'node-sha.txt').read_text().splitlines())}
    assert digest(inputs / 'node.xz').hexdigest() == node_sums[node_prefix + '.tar.xz']
    artifacts = {name: {'url': url, 'sha256': digest(inputs / name).hexdigest()}
                 for name, url in origins['artifact_urls'].items()}
    mapping = {'playwright': 'playwright', 'playwright-core': 'playwright/node_modules/playwright-core'}
    files = {}
    version = None

    with output.open('xb') as stream, gzip.GzipFile(fileobj=stream, filename='', mode='wb', mtime=0,
                                                   compresslevel=5) as packed, \
            tarfile.open(fileobj=packed, mode='w|') as result:
        def add(name, data, size, mode=0o644):
            path = PurePosixPath(name)
            assert name == path.as_posix() and not path.is_absolute() and '..' not in path.parts
            assert name not in files
            entry = tarfile.TarInfo(name)
            entry.size = size
            entry.mode = mode
            reader = HashedReader(data)
            result.addfile(entry, reader)
            files[name] = {'sha256': reader.checksum.hexdigest(), 'bytes': size}

        with tarfile.open(inputs / 'node.xz') as archive:
            for member, name, mode in (('bin/node', 'node', 0o755), ('LICENSE', 'licenses/node-LICENSE.txt', 0o644)):
                source = archive.getmember(f'{node_prefix}/{member}')
                assert source.isfile()
                with archive.extractfile(source) as data:
                    add(name, data, source.size, mode)

        for npm, prefix in mapping.items():
            package = inputs / (npm + '.tgz')
            meta = json.loads((inputs / (npm + '.json')).read_text())
            integrity = 'sha512-' + b64encode(digest(package, 'sha512').digest()).decode('ascii')
            assert meta['name'] == npm and meta['dist']['integrity'] == integrity
            version = meta['version'] if version is None else version
            assert version == meta['version']
            artifacts[package.name]['integrity'] = integrity
            artifacts[package.name]['git_commit'] = meta['gitHead']
            with tarfile.open(package) as archive:
                if npm == 'playwright-core':
                    with archive.extractfile('package/browsers.json') as data:
                        definitions = json.load(data)['browsers']
                    expected, = (row for row in definitions if row['name'] == 'chromium-headless-shell')
                    assert expected['browserVersion'] == chrome['version']
                for entry in archive:
                    if entry.isdir():
                        continue
                    assert entry.isfile() and entry.name.startswith('package/')
                    with archive.extractfile(entry) as data:
                        add(prefix + '/' + entry.name.removeprefix('package/'), data, entry.size)

        with ZipFile(inputs / 'chrome.zip') as archive:
            for entry in archive.infolist():
                if entry.is_dir():
                    continue
                prefix = 'chrome-headless-shell-linux64/'
                assert entry.filename.startswith(prefix) and not stat.S_ISLNK(entry.external_attr >> 16)
                name = 'chromium/' + entry.filename.removeprefix(prefix)
                with archive.open(entry) as data:
                    add(name, data, entry.file_size, 0o755 if name == 'chromium/chrome-headless-shell' else 0o644)

        with tarfile.open(prior) as archive:
            for entry in archive:
                if entry.isfile() and entry.name.startswith('nss/'):
                    with archive.extractfile(entry) as data:
                        add(entry.name, data, entry.size)
                    assert all(files[entry.name][key] == prior_inventory['files'][entry.name][key]
                               for key in ('bytes', 'sha256'))

        for name in ('nss-copyright.txt', 'nspr-copyright.txt'):
            source = review / name
            assert digest(source).hexdigest() == prior_inventory['copied_notice_and_metadata_hashes'][name]
            with source.open('rb') as data:
                add('licenses/' + name, data, source.stat().st_size)

    assert {'node', 'chromium/chrome-headless-shell', 'chromium/LICENSE.headless_shell',
            'playwright/package.json', 'playwright/node_modules/playwright-core/browsers.json'} <= files.keys()
    assert sum(name.startswith('nss/') for name in files) == 12
    return {'runtime_sha256': digest(output).hexdigest(), 'browser': chrome['version'],
            'playwright': version, 'node': origins['node_release'], 'upstream_archives': artifacts,
            'prior_nss_runtime_sha256': prior_inventory['runtime_sha256'],
            'files': dict(sorted(files.items())), 'private_trial_only': True}


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ('inputs', 'prior', 'review', 'output'):
        parser.add_argument(name, type=Path)
    args = parser.parse_args()
    print(json.dumps(assemble(args.inputs, args.prior, args.review, args.output), indent=2))
