"""Origin joins must preserve actual bytes and expose missing evidence."""
import csv
import base64
import hashlib
import importlib.util
import io
import json
import marshal
from pathlib import Path
import shutil
import sys
import tempfile
import types
import unittest
from unittest.mock import patch
import zipfile
import py_compile


MODULE_PATH = Path(__file__).resolve().parents[1] / 'packaging/native-linux/inventory.py'
spec = importlib.util.spec_from_file_location('dla_package_inventory', MODULE_PATH)
inventory = importlib.util.module_from_spec(spec)
spec.loader.exec_module(inventory)


class PackageInventoryTests(unittest.TestCase):
    def test_intact_worker_wheel_is_attributed_without_installing_it(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / 'yt_dlp-2026.10.26-py3-none-any.whl'
            metadata = 'yt_dlp-2026.10.26.dist-info/'
            licence = b'Exact wheel license\r\n'
            with zipfile.ZipFile(source, 'w') as wheel:
                wheel.writestr(metadata + 'METADATA',
                               'Name: yt-dlp\nVersion: 2026.10.26\nLicense-File: LICENSE\n')
                wheel.writestr(metadata + 'licenses/LICENSE', licence)
            digest = hashlib.sha256(source.read_bytes()).hexdigest()
            lock = root / 'requirements-media.lock'
            lock.write_text(f'yt-dlp==2026.10.26 --hash=sha256:{digest}\n')
            payload = {'name': inventory.MEDIA_WHEEL_DIR + source.name, 'sha256': digest}
            record = inventory._bundled_media_distribution(source, payload, lock)
            self.assertEqual(payload['distribution'], 'yt-dlp@2026.10.26')
            self.assertEqual(payload['source_sha256'], digest)
            self.assertEqual(record['scope'], 'shipped')
            self.assertEqual(record['wheel_license_files'],
                             {metadata + 'licenses/LICENSE': hashlib.sha256(licence).hexdigest()})
            with source.open('ab') as output:
                output.write(b'changed')
            with self.assertRaisesRegex(ValueError, 'bytes differ from the pinned input'):
                inventory._bundled_media_distribution(source, payload, lock)

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.build = self.root / 'build/dla'
        self.bundle = self.root / 'dist/dla-native-poc'
        self.site = self.root / 'venv/lib/python3.12/site-packages'
        self.wheels = self.root / 'wheels'
        for path in (self.build, self.bundle / '_internal', self.site, self.wheels):
            path.mkdir(parents=True)
        self.application = self.root / 'source'
        self.app = self.application / 'drive_downloader/app.py'
        self.write(self.app, b'app source\n')
        self.write(self.application / 'drive_downloader/engine.py', b'engine\n')
        self.launcher = self.root / 'packaging/launcher.py'
        self.write(self.launcher, b'launcher\n')
        self.widget = self.site / 'widget/__init__.py'
        self.extra = self.site / 'widget/extra.py'
        self.hook = self.site / 'widget/runtime.py'
        for path in (self.widget, self.extra, self.hook):
            self.write(path, b'widget source\n')
        self.write(self.site / 'widget/data.bin', b'wheel data')
        self.meta = self.site / 'widget-1.0.dist-info'
        self.write(self.meta / 'METADATA', b'Metadata-Version: 2.1\nName: widget\nVersion: 1.0\nLicense: MIT\n')
        self.write(self.meta / 'licenses/LICENSE', b'full licence\n')
        self.write(self.meta / 'licenses/AUTHORS', b'authors\n')
        self.write(self.site / 'widget/NOTICE', b'package-level notice\n')
        entries = [p.relative_to(self.site).as_posix() for p in self.site.rglob('*') if p.is_file()]
        record = io.StringIO()
        csv.writer(record).writerows((name, '', '') for name in entries)
        self.write(self.meta / 'RECORD', record.getvalue().encode())
        with zipfile.ZipFile(self.wheels / 'widget-1.0-py3-none-any.whl', 'w') as archive:
            for path in self.site.rglob('*'):
                if path.is_file():
                    archive.write(path, path.relative_to(self.site).as_posix())
            archive.writestr('widget/_vendor/other-2.0.dist-info/METADATA', 'Name: other\nVersion: 2.0\n')
        self.lock = self.root / 'requirements.lock'
        self.lock.write_text('widget==1.0 --hash=sha256:' + inventory._hash(self.wheels / 'widget-1.0-py3-none-any.whl'))
        self.write(self.build / 'dla-native-poc', b'fake archive container')
        shutil.copy2(self.build / 'dla-native-poc', self.bundle / 'dla-native-poc')
        with zipfile.ZipFile(self.build / 'base_library.zip', 'w') as archive:
            archive.writestr('widget/extra.pyc', b'exact compiled base member')
        shutil.copy2(self.build / 'base_library.zip', self.bundle / '_internal/base_library.zip')
        self.write(self.bundle / '_internal/widget/data.bin', b'wheel data')
        self.analysis = [[], [], [], [], {}, [], [], False, {}, 0, [], [], '3.12', [], [], [], [], [], [], []]
        self.analysis[0], self.analysis[1] = [str(self.launcher)], [str(self.application)]
        self.analysis[19] = [('widget.extra', str(self.extra), 'PYMODULE')]
        self.collect = [('dla-native-poc', str(self.build / 'dla-native-poc'), 'EXECUTABLE'),
                        ('base_library.zip', str(self.build / 'base_library.zip'), 'DATA'),
                        ('widget/data.bin', str(self.site / 'widget/data.bin'), 'DATA')]
        self.pure = [('widget', str(self.widget), 'PYMODULE'), ('drive_downloader.app', str(self.app), 'PYMODULE')]
        self.pkg = [('launcher', str(self.launcher), 'PYSOURCE'), ('widget_runtime', str(self.hook), 'PYSOURCE')]
        self.save_tocs()
        testcase = self

        class Embedded:
            toc = {'widget': (), 'drive_downloader.app': ()}

            def extract(self, name, raw=False):
                return ('compiled:' + name).encode()

        class Reader:
            def __init__(self, path):
                testcase.assertEqual(Path(path), testcase.bundle / 'dla-native-poc')
                self.toc = {'PYZ.pyz': (), 'launcher': (), 'widget_runtime': ()}

            def extract(self, name):
                return ('script:' + name).encode()

            def open_embedded_archive(self, name):
                testcase.assertEqual(name, 'PYZ.pyz')
                return Embedded()

        self.readers = types.ModuleType('PyInstaller.archive.readers')
        self.readers.CArchiveReader = Reader
        self.patch = patch.dict(sys.modules, {'PyInstaller': types.ModuleType('PyInstaller'),
                                              'PyInstaller.archive': types.ModuleType('PyInstaller.archive'),
                                              'PyInstaller.archive.readers': self.readers})
        self.patch.start()

    def tearDown(self):
        self.patch.stop()
        self.temp.cleanup()

    @staticmethod
    def write(path, body):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(body)

    def save_tocs(self):
        for name, value in (('Analysis', self.analysis), ('COLLECT', [self.collect]),
                            ('PYZ', ['output', self.pure]), ('PKG', ['output', {}, self.pkg]),
                            ('EXE', [])):
            (self.build / (name + '-00.toc')).write_text(repr(value))

    def generate(self):
        return inventory.create_inventory(self.build, self.bundle, self.site,
                                          wheels_dir=self.wheels, lock_path=self.lock)

    def test_actual_members_join_sources_and_package_level_notices_without_licence_claim(self):
        result = self.generate()
        self.assertFalse(result['claims']['license_clearance'])
        self.assertEqual(result['claims']['completeness'], 'complete')
        self.assertEqual(result['unresolved'], [])
        self.assertEqual((len(result['payload']), len(result['embedded_modules']), len(result['runtime_scripts'])), (3, 3, 2))
        dist = result['distributions'][0]
        self.assertEqual((dist['id'], dist['scope'], dist['wheel_hash_locked']), ('widget@1.0', 'shipped', True))
        self.assertEqual({Path(path).name for path in dist['license_files']}, {'LICENSE', 'AUTHORS', 'NOTICE'})
        self.assertEqual(dist['license_file_hashes'][str(self.site / 'widget/NOTICE')],
                         hashlib.sha256(b'package-level notice\n').hexdigest())
        item = next(item for item in result['embedded_modules'] if item['name'] == 'widget')
        self.assertEqual(item['source_sha256'], hashlib.sha256(self.widget.read_bytes()).hexdigest())
        self.assertEqual(item['embedded_sha256'], hashlib.sha256(b'compiled:widget').hexdigest())
        self.assertEqual(item['distribution'], 'widget@1.0')
        self.assertTrue(item['unmodified_from_wheel'])
        self.assertEqual(item['wheel_source_sha256'], item['source_sha256'])
        self.assertEqual(item['wheel_member'], 'widget/__init__.py')
        self.assertTrue(dist['metadata_matches_wheel'])
        self.assertTrue(dist['license_files_match_wheel'])
        self.assertNotIn(str(self.root), dist['id'])
        self.assertIn('base_library.zip#widget.extra', dist['files'])
        json.dumps(result)  # Entire result is a portable JSON payload.

    def test_unlisted_payload_and_byte_drift_are_explicit_unresolved(self):
        self.write(self.bundle / '_internal/unrecorded.so', b'unknown third party')
        self.write(self.bundle / '_internal/widget/data.bin', b'changed bytes')
        result = self.generate()
        self.assertEqual(result['claims']['completeness'], 'unresolved')
        self.assertEqual({item['reason'] for item in result['unresolved']},
                         {'Payload is absent from COLLECT', 'Payload bytes differ from recorded COLLECT source'})

    def test_missing_embedded_source_does_not_claim_complete(self):
        self.app.unlink()
        result = self.generate()
        self.assertEqual(result['unresolved'][0]['reason'], 'Recorded source file is missing')
        item = next(item for item in result['embedded_modules'] if item['name'] == 'drive_downloader.app')
        self.assertIn('embedded_sha256', item)
        self.assertNotIn('source_sha256', item)

    def update_record_hash(self, relative):
        path = self.site / relative
        rows = list(csv.reader((self.meta / 'RECORD').read_text().splitlines()))
        digest = base64.urlsafe_b64encode(hashlib.sha256(path.read_bytes()).digest()).rstrip(b'=').decode()
        for row in rows:
            if row[0] == relative:
                row[1:] = ['sha256=' + digest, str(path.stat().st_size)]
        data = io.StringIO()
        csv.writer(data).writerows(rows)
        (self.meta / 'RECORD').write_text(data.getvalue())

    def test_shipped_source_tamper_is_detected_even_with_updated_installed_record(self):
        original_hash = inventory._hash(self.widget)
        self.write(self.widget, b'modified source matching a rewritten RECORD\n')
        self.update_record_hash('widget/__init__.py')
        result = self.generate()
        item = next(item for item in result['embedded_modules'] if item['name'] == 'widget')
        self.assertFalse(item['unmodified_from_wheel'])
        self.assertEqual(item['wheel_source_sha256'], original_hash)
        self.assertNotEqual(item['source_sha256'], original_hash)
        self.assertTrue(any(item['reason'] == 'Shipped source bytes differ from pinned wheel member'
                            for item in result['unresolved']))
        self.assertEqual(result['claims']['completeness'], 'unresolved')

    def test_installed_metadata_tamper_is_detected_even_with_updated_record(self):
        self.write(self.meta / 'METADATA', b'Name: widget\nVersion: 1.0\nLicense: substituted text\n')
        self.update_record_hash('widget-1.0.dist-info/METADATA')
        result = self.generate()
        self.assertFalse(result['distributions'][0]['metadata_matches_wheel'])
        self.assertIn({'item': 'widget@1.0', 'reason': 'Installed distribution metadata differs from pinned wheel metadata'},
                      result['unresolved'])

    def test_notice_text_tamper_cannot_supply_false_licence_evidence(self):
        self.write(self.site / 'widget/NOTICE', b'altered attribution\n')
        self.update_record_hash('widget/NOTICE')
        result = self.generate()
        self.assertFalse(result['distributions'][0]['license_files_match_wheel'])
        self.assertIn({'item': 'widget@1.0', 'reason': 'Installed licence or attribution files differ from pinned wheel members'},
                      result['unresolved'])

    def test_installed_build_only_distribution_without_wheel_stays_unresolved(self):
        self.write(self.site / 'pip-24.0.dist-info/METADATA', b'Name: pip\nVersion: 24.0\n')
        result = self.generate()
        pip = next(dist for dist in result['distributions'] if dist['name'] == 'pip')
        self.assertEqual((pip['scope'], pip['origin'], pip['wheel_sha256']), ('build', 'installed-metadata-only', None))
        self.assertEqual(result['unresolved'], [{'item': 'pip@24.0', 'reason': 'Build distribution has no pinned local wheel origin'}])

    def test_unsafe_collect_destination_and_base_archive_members_reject(self):
        self.collect.append(('../outside', str(self.widget), 'DATA'))
        self.save_tocs()
        with self.assertRaisesRegex(ValueError, 'Unsafe or duplicate'):
            self.generate()
        self.collect.pop()
        self.save_tocs()
        with zipfile.ZipFile(self.bundle / '_internal/base_library.zip', 'w') as archive:
            archive.writestr('../escape.pyc', b'data')
        with self.assertRaisesRegex(ValueError, 'Unexpected base-library'):
            self.generate()

    def test_exact_copied_native_binding_requires_matching_original_bytes(self):
        native = self.root / 'native-site'
        self.write(native / 'gi/core.py', b'original')
        copied = self.site / 'gi/core.py'
        self.write(copied, b'original')
        dist = {'pygobject@3.48.2': {'name': 'pygobject', 'scope': 'build', 'files': []}}
        origin = inventory._Origins(self.site, dist, {}, [], set(), self.build)
        item = {'name': 'gi.core', 'container': 'PYZ.pyz'}
        with patch.object(inventory, 'NATIVE_SITE', native):
            origin.attach(item, copied)
        self.assertEqual(item['distribution'], 'pygobject@3.48.2')
        self.assertEqual(item['original_path'], str(native / 'gi/core.py'))
        self.write(copied, b'changed')
        changed = {'name': 'gi.changed', 'container': 'PYZ.pyz'}
        with patch.object(inventory, 'NATIVE_SITE', native):
            origin.attach(changed, copied)
        self.assertNotIn('distribution', changed)
        self.assertEqual(origin.unresolved[-1]['reason'], 'Source has no distribution, package or application mapping')

    def test_native_package_mapping_preserves_version_source_and_copyright_hash(self):
        copied = self.site / 'gi/core.py'
        native = self.root / 'native-site/gi/core.py'
        self.write(copied, b'matching')
        self.write(native, b'matching')
        origin = inventory._Origins(self.site, {'pygobject@3.48.2': {'name': 'pygobject', 'scope': 'build', 'files': []}},
                                    {}, [], set(), self.build)
        item = {'name': 'gi.core', 'container': 'PYZ.pyz'}
        with patch.object(inventory, 'NATIVE_SITE', native.parents[1]):
            origin.attach(item, copied)
        package = {'id': 'python3-gi@3.48.2-1', 'name': 'python3-gi', 'version': '3.48.2-1',
                   'source_name': 'pygobject', 'source_version': '3.48.2-1', 'copyright_path': '/example/copyright',
                   'copyright_sha256': 'a' * 64, 'files': []}
        with patch.object(inventory, '_dpkg_owners', return_value={str(native): {'python3-gi'}}), \
                patch.object(inventory, '_dpkg_packages', return_value={'python3-gi': package}):
            result = origin.finish_native()
        self.assertEqual(item['package'], package['id'])
        self.assertEqual(result[0]['source_name'], 'pygobject')
        self.assertEqual(result[0]['copyright_sha256'], 'a' * 64)
        self.assertEqual(result[0]['files'][0]['original_path'], str(native))

    def pip_bootstrap(self):
        meta = self.site / 'pip-24.0.dist-info'
        self.write(meta / 'METADATA', b'Name: pip\nVersion: 24.0\n')
        self.write(meta / 'entry_points.txt', b'[console_scripts]\npip = pip._internal.cli.main:main\n')
        self.write(meta / 'RECORD', b'wheel record placeholder')
        self.write(self.site / 'pip/__init__.py', b'value = 1\n')
        template = '# -*- coding: utf-8 -*-\nfrom %(module)s import %(import_name)s\n%(func)s()\n'
        self.write(self.site / 'pip/_vendor/distlib/scripts.py', ('SCRIPT_TEMPLATE = ' + repr(template)).encode())
        native_wheels = self.root / 'native-wheels'
        native_wheels.mkdir()
        wheel = native_wheels / 'pip-24.0-py3-none-any.whl'
        with zipfile.ZipFile(wheel, 'w') as archive:
            for root in (self.site / 'pip', meta):
                for path in root.rglob('*'):
                    if path.is_file():
                        archive.write(path, path.relative_to(self.site).as_posix())
        self.write(meta / 'INSTALLER', b'pip\n')
        self.write(meta / 'REQUESTED', b'')
        py_compile.compile(str(self.site / 'pip/__init__.py'), doraise=True)
        script = self.site.parents[2] / 'bin/pip'
        body = template % {'module': 'pip._internal.cli.main', 'import_name': 'main', 'func': 'main'}
        self.write(script, ('#!' + str(script.parent / 'python3') + '\n' + body).encode())
        info = {'name': 'pip', 'version': '24.0', 'scope': 'build', 'origin': 'installed-metadata-only',
                'metadata_path': str(meta)}
        self.pip_record(meta, script)
        return info, wheel, script

    def pip_record(self, meta, script):
        rows = []
        for root in (self.site / 'pip', meta):
            for path in sorted(root.rglob('*')):
                if path.is_file():
                    name = path.relative_to(self.site).as_posix()
                    if path.name == 'RECORD':
                        rows.append((name, '', ''))
                    else:
                        digest = base64.urlsafe_b64encode(hashlib.sha256(path.read_bytes()).digest()).rstrip(b'=').decode()
                        rows.append((name, 'sha256=' + digest, str(path.stat().st_size)))
        digest = base64.urlsafe_b64encode(hashlib.sha256(script.read_bytes()).digest()).rstrip(b'=').decode()
        rows.append(('../../../bin/pip', 'sha256=' + digest, str(script.stat().st_size)))
        record = io.StringIO()
        csv.writer(record).writerows(rows)
        (meta / 'RECORD').write_text(record.getvalue())

    def test_native_pip_bootstrap_verifies_generated_files_without_claiming_pypi_lock(self):
        info, wheel, _ = self.pip_bootstrap()
        native = {'id': 'python3-pip-whl@24.0-1', 'name': 'python3-pip-whl', 'version': '24.0-1',
                  'source_name': 'python-pip', 'source_version': '24.0-1', 'copyright_path': '/example/pip/copyright',
                  'copyright_sha256': 'b' * 64, 'files': []}
        with patch.object(inventory, 'NATIVE_WHEELS', wheel.parent), \
                patch.object(inventory, '_dpkg_owners', return_value={str(wheel): {'python3-pip-whl'}}), \
                patch.object(inventory, '_dpkg_packages', return_value={'python3-pip-whl': native}):
            inventory._native_bootstrap_origin(info, self.site)
        self.assertEqual(info['scope'], 'build')
        self.assertEqual(info['origin'], 'native-bootstrap-wheel')
        self.assertTrue(info['bootstrap_locked'])
        self.assertFalse(info['wheel_hash_locked'])
        self.assertEqual(info['wheel_sha256'], inventory._hash(wheel))
        self.assertEqual(info['native_origin']['source_name'], 'python-pip')
        counts = info['native_bootstrap']['verified_file_counts']
        self.assertEqual(counts['generated-bytecode-verified'], 1)
        self.assertEqual(counts['generated-console-wrapper-verified'], 1)
        self.assertEqual(counts['generated-record'], 1)

    def test_bootstrap_installed_source_drift_remains_unresolved_even_with_updated_record(self):
        info, wheel, script = self.pip_bootstrap()
        self.write(self.site / 'pip/__init__.py', b'value = 2\n')
        self.pip_record(Path(info['metadata_path']), script)
        with patch.object(inventory, 'NATIVE_WHEELS', wheel.parent):
            inventory._native_bootstrap_origin(info, self.site)
        self.assertEqual(info['origin'], 'installed-metadata-only')
        self.assertNotIn('bootstrap_locked', info)
        self.assertIn('wheel bytes differ', info['bootstrap_verification_error'])

    def test_long_bootstrap_trampoline_exact_bytes_and_argument_tampering(self):
        self.site = self.root / ('long-path-' * 14) / 'venv/lib/python3.12/site-packages'
        self.site.mkdir(parents=True)
        info, wheel, script = self.pip_bootstrap()
        _, body = script.read_bytes().split(b'\n', 1)
        executable = str(script.parent / 'python3').encode()
        script.write_bytes(b"#!/bin/sh\n'''exec' " + executable
                           + b' "$0" "$@"\n' + b"' '''\n" + body)
        self.pip_record(Path(info['metadata_path']), script)
        result = inventory._verify_native_pip(info, self.site, wheel)
        self.assertEqual(result['verified_file_counts']['generated-console-wrapper-verified'], 1)
        script.write_bytes(script.read_bytes().replace(b'"$@"', b'--unexpected "$@"'))
        self.pip_record(Path(info['metadata_path']), script)
        with self.assertRaisesRegex(ValueError, 'console wrapper differs'):
            inventory._verify_native_pip(info, self.site, wheel)

    def test_bootstrap_cached_bytecode_and_unrecorded_files_cannot_bypass_origin_check(self):
        info, wheel, script = self.pip_bootstrap()
        source = self.site / 'pip/__init__.py'
        cache = Path(importlib.util.cache_from_source(str(source)))
        raw = cache.read_bytes()
        cache.write_bytes(raw[:16] + marshal.dumps(compile('value = 99\n', str(source), 'exec')))
        self.pip_record(Path(info['metadata_path']), script)
        with self.assertRaisesRegex(ValueError, 'bytecode differs'):
            inventory._verify_native_pip(info, self.site, wheel)
        self.write(self.site / 'pip/unrecorded.py', b'unknown input')
        with self.assertRaisesRegex(ValueError, 'unrecorded or missing'):
            inventory._verify_native_pip(info, self.site, wheel)


if __name__ == '__main__':
    unittest.main()
