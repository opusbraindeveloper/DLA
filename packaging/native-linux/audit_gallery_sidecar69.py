"""Bind the integration69 browser files to their exact upstream inputs."""
import argparse
from base64 import b64decode, b64encode
from hashlib import file_digest
import json
from pathlib import Path, PurePosixPath
import re
import subprocess
import tarfile
from zipfile import ZipFile


NODE = 'node-v24.15.0'
UBUNTU = {
    'nss': ('libnss3_3.98-1ubuntu0.3_amd64.deb', 'nss_3.98-1ubuntu0.3.dsc',
            'e11fdf8c09a068d0f0c3fd90ed971253dfed7227cc20d3d487fd615d4771f1bb', '2:3.98-1ubuntu0.3'),
    'nspr': ('libnspr4_4.35-1.1build1_amd64.deb', 'nspr_4.35-1.1build1.dsc',
             'e579e72d091f6c7a13f5a756c31065b15aae5b81840d61b069355aa2283c07b4', '2:4.35-1.1build1'),
}


def sha(path):
    with path.open('rb') as stream:
        return file_digest(stream, 'sha256').hexdigest()


def tar_files(archive):
    files = {}
    for entry in archive:
        if entry.isfile():
            name = PurePosixPath(entry.name).as_posix()
            assert name not in files
            with archive.extractfile(entry) as stream:
                files[name] = {'bytes': entry.size, 'sha256': file_digest(stream, 'sha256').hexdigest()}
    return files


def read_tar(path, items=()):
    with tarfile.open(path) as archive:
        return tar_files(archive), {item: archive.extractfile(item).read() for item in items}


def read_deb(path):
    with subprocess.Popen(['dpkg-deb', '--fsys-tarfile', path], stdout=subprocess.PIPE) as proc:
        with tarfile.open(fileobj=proc.stdout, mode='r|') as archive:
            files = tar_files(archive)
        assert proc.wait() == 0
    return files


def dsc_sources(path):
    text = path.read_text()
    lines = text.partition('\nChecksums-Sha256:\n')[2].partition('\nFiles:')[0].splitlines()
    assert lines and all(re.fullmatch(r' [a-f0-9]{64} \d+ [\w.+~-]+', line) for line in lines)
    return {name: {'sha256': digest, 'bytes': int(size)} for digest, size, name in
            (line.split() for line in lines)}


def compare(sidecar, inputs, output):
    files, _ = read_tar(sidecar)
    assert len(files) == 898
    origins, notices, components = {}, {}, {}
    binary_urls = json.loads((inputs / 'download-urls.json').read_text())
    source_urls = json.loads((inputs / 'source-urls.json').read_text())

    def match(component, prefix, expected, *, exclude=''):
        actual = {name.removeprefix(prefix): entry for name, entry in files.items()
                  if name.startswith(prefix) and (not exclude or not name.startswith(exclude))}
        assert actual == expected, (component, sorted(actual.keys() ^ expected.keys()))
        for name in actual:
            origins[prefix + name] = component

    chrome_zip = inputs / 'chrome-headless-shell-linux64.zip'
    with ZipFile(chrome_zip) as archive:
        chrome = {}
        for entry in archive.infolist():
            if not entry.is_dir():
                with archive.open(entry) as stream:
                    chrome[entry.filename.removeprefix('chrome-headless-shell-linux64/')] = {
                        'bytes': entry.file_size, 'sha256': file_digest(stream, 'sha256').hexdigest(),
                    }
    match('Chrome Headless Shell', 'chromium/', chrome)
    chrome_meta = json.loads((inputs / 'chromium.json').read_text())
    assert chrome_meta['version'] == '153.0.8010.12'
    chrome_license = b64decode((inputs / 'chromium-LICENSE.b64').read_bytes())
    chrome_deps = b64decode((inputs / 'chromium-DEPS.b64').read_bytes())
    notices['chromium-source-LICENSE.txt'] = chrome_license
    notices['chromium-source-DEPS'] = chrome_deps
    components['Chrome Headless Shell'] = {
        'version': chrome_meta['version'], 'binary_archive_sha256': sha(chrome_zip),
        'binary_archive_url': binary_urls[chrome_zip.name],
        'source_commit': '971a7443b0c9b0a9b2860529b33331b76077ec62',
        'notice_in_sidecar': 'chromium/LICENSE.headless_shell',
    }

    node_sums = {name: digest for digest, name in
                 (line.split() for line in (inputs / 'node-sha.txt').read_text().splitlines())}
    node_binary = inputs / (NODE + '-linux-x64.tar.xz')
    node_source = inputs / (NODE + '.tar.xz')
    assert sha(node_binary) == node_sums[node_binary.name] and sha(node_source) == node_sums[node_source.name]
    node, license_file = read_tar(node_binary, (NODE + '-linux-x64/LICENSE',))
    assert files['node'] == node[NODE + '-linux-x64/bin/node']
    origins['node'] = 'Node.js'
    notices['node-LICENSE.txt'] = license_file[NODE + '-linux-x64/LICENSE']
    components['Node.js'] = {
        'version': '24.15.0', 'binary_archive_sha256': node_sums[node_binary.name],
        'source_archive_sha256': node_sums[node_source.name], 'source_archive_url': source_urls[node_source.name],
        'binary_archive_url': binary_urls[node_binary.name],
    }

    for npm in ('playwright', 'playwright-core'):
        meta = json.loads((inputs / (npm + '.json')).read_text())
        archive_path = inputs / (npm + '-1.59.1.tgz')
        with archive_path.open('rb') as stream:
            integrity = 'sha512-' + b64encode(file_digest(stream, 'sha512').digest()).decode('ascii')
        assert meta['version'] == '1.59.1' and meta['dist']['integrity'] == integrity
        expected, _ = read_tar(archive_path)
        prefix = 'playwright/' if npm == 'playwright' else 'playwright/node_modules/playwright-core/'
        exclude = 'playwright/node_modules/' if npm == 'playwright' else ''
        match(npm, prefix, {key.removeprefix('package/'): value for key, value in expected.items()}, exclude=exclude)
        components[npm] = {'version': meta['version'], 'source_commit': meta['gitHead'],
                           'license_metadata': meta['license'], 'binary_archive_sha256': sha(archive_path),
                           'binary_archive_url': binary_urls[archive_path.name], 'npm_integrity_sha512': integrity}
        if npm == 'playwright-core':
            with tarfile.open(archive_path) as archive:
                browsers = json.load(archive.extractfile('package/browsers.json'))['browsers']
            standard, = (item for item in browsers if item['name'] == 'chromium-headless-shell')
            components[npm]['default_chrome_headless_shell'] = standard['browserVersion']

    for source, (deb_name, dsc_name, exact_deb_sha, version) in UBUNTU.items():
        deb = inputs / deb_name
        assert sha(deb) == exact_deb_sha
        payload = read_deb(deb)
        for name in files:
            if name.startswith('nss/') and (lib := 'usr/lib/x86_64-linux-gnu/' + Path(name).name) in payload:
                assert files[name] == payload[lib] and name not in origins
                origins[name] = source
        with subprocess.Popen(['dpkg-deb', '--fsys-tarfile', deb], stdout=subprocess.PIPE) as proc:
            with tarfile.open(fileobj=proc.stdout, mode='r|') as archive:
                for entry in archive:
                    if PurePosixPath(entry.name).as_posix() == f'usr/share/doc/lib{source}{3 if source == "nss" else 4}/copyright':
                        notices[source + '-copyright.txt'] = archive.extractfile(entry).read()
            assert proc.wait() == 0 and source + '-copyright.txt' in notices
        sources = dsc_sources(inputs / dsc_name)
        for name, descriptor in sources.items():
            assert sha(inputs / name) == descriptor['sha256'] and (inputs / name).stat().st_size == descriptor['bytes']
            descriptor['url'] = source_urls[name]
        notices[dsc_name] = (inputs / dsc_name).read_bytes()
        components[source] = {'ubuntu_version': version, 'binary_archive_sha256': exact_deb_sha,
                              'binary_archive_url': binary_urls[deb_name], 'dsc_url': binary_urls[dsc_name],
                              'sources_verified': sources}

    assert origins.keys() == files.keys()
    output.mkdir()
    for name, data in notices.items():
        (output / name).write_bytes(data)
    result = {
        'runtime_sha256': sha(sidecar),
        'files': {name: {**entry, 'component': origins[name]} for name, entry in sorted(files.items())},
        'components': components,
        'copied_notice_and_metadata_hashes': {name: sha(output / name) for name in sorted(notices)},
        'physical_hardware_independent_build': False,
        'distribution_approval': False,
    }
    (output / 'inventario.json').write_text(json.dumps(result, indent=2) + '\n')
    return result


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('sidecar', type=Path)
    parser.add_argument('inputs', type=Path)
    parser.add_argument('output', type=Path)
    args = parser.parse_args()
    result = compare(args.sidecar, args.inputs, args.output)
    print(f"{len(result['files'])} verified browser files")
