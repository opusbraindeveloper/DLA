import hashlib
import json
from pathlib import Path
import runpy
import unittest


binding = runpy.run_path(str(Path(__file__).resolve().parents[1]
                             / 'packaging/native-linux/inventory_binding.py'))['binding']


class InventoryBindingTests(unittest.TestCase):
    @staticmethod
    def fixture(root, generated):
        build, source = f'{root}/build', f'{root}/snapshot'
        license_path = f'{build}/venv/package/LICENSE'
        return {
            'schema_version': 1,
            'executable_sha256': 'binary',
            'artifact_binding_roots': {'build': build, 'source': source},
            'payload': [{'name': 'file', 'source_path': f'{source}/file', 'sha256': 'payload'}],
            'embedded_modules': [],
            'runtime_scripts': [],
            'bootloaders': [],
            'inputs': [{'path': f'{build}/build/dla/Analysis-00.toc', 'sha256': generated},
                       {'path': f'{source}/requirements.lock', 'sha256': 'lock'}],
            'distributions': [{
                'name': 'pip', 'origin': 'native-bootstrap-wheel', 'wheel_sha256': 'exact-wheel',
                'license_files': [license_path], 'license_file_hashes': {license_path: 'license'},
                'native_bootstrap': {
                    'record_sha256': generated,
                    'verified_files': [
                        {'name': 'module.py', 'kind': 'wheel-member', 'sha256': 'member', 'size': 10},
                        {'name': 'module.pyc', 'kind': 'generated-bytecode-verified',
                         'sha256': generated, 'size': len(generated)},
                    ],
                },
            }],
        }

    @staticmethod
    def digest(inventory):
        return binding(json.dumps(inventory).encode(), inventory)

    def test_independent_paths_and_generated_metadata_have_same_binding(self):
        first, second = self.fixture('/a', 'first'), self.fixture('/independent/path', 'second')
        original = json.dumps(first)
        self.assertNotEqual(original, json.dumps(second))
        self.assertEqual(self.digest(first), self.digest(second))
        self.assertEqual(self.digest(first)['inventory_binding'], 'path-relative-v1')
        self.assertEqual(json.dumps(first), original)

    def test_binds_payload_locked_input_license_and_wheel_member_hashes(self):
        first = self.fixture('/a', 'run')
        for target in ('payload', 'lock', 'license', 'wheel member'):
            with self.subTest(target=target):
                alternate = self.fixture('/a', 'run')
                package = alternate['distributions'][0]
                if target == 'payload':
                    alternate['payload'][0]['sha256'] = 'other'
                elif target == 'lock':
                    alternate['inputs'][1]['sha256'] = 'other'
                elif target == 'license':
                    package['license_file_hashes'][package['license_files'][0]] = 'other'
                else:
                    package['native_bootstrap']['verified_files'][0]['sha256'] = 'other'
                self.assertNotEqual(self.digest(first), self.digest(alternate))

    def test_portable_media_wheel_keeps_identity_and_ignores_only_location(self):
        first, second = self.fixture('/a', 'run'), self.fixture('/elsewhere', 'run')
        for item, path in ((first, '/media/cache/one/media-1.0-py3-none-any.whl'),
                           (second, '/elsewhere/build/other/media-1.0-py3-none-any.whl')):
            digest = 'a' * 64
            item['distributions'].append({'id': 'media@1.0', 'name': 'media', 'origin': 'bundled-locked-wheel',
                                          'wheel_sha256': digest, 'wheel_hash_locked': True, 'wheel_path': path})
            item['payload'].append({'distribution': 'media@1.0', 'sha256': digest,
                                    'source_sha256': digest, 'source_path': path})
        self.assertNotEqual(self.digest(first), self.digest(second))
        for item in (first, second):
            item['artifact_binding_scheme'] = 'path-relative-v2'
        self.assertEqual(self.digest(first), self.digest(second))
        self.assertEqual(self.digest(first)['inventory_binding'], 'path-relative-v2')
        second['distributions'][-1]['wheel_sha256'] = second['payload'][-1]['sha256'] = 'b' * 64
        second['payload'][-1]['source_sha256'] = 'b' * 64
        self.assertNotEqual(self.digest(first), self.digest(second))
        second['payload'][-1]['source_sha256'] = 'c' * 64
        with self.assertRaisesRegex(ValueError, 'does not match the shipped payload'):
            self.digest(second)

    def test_legacy_raw_inventory_and_ambiguous_binding_roots(self):
        raw = b'{ "schema_version": 1 }\n'
        self.assertEqual(binding(raw, json.loads(raw)), {'inventory_sha256': hashlib.sha256(raw).hexdigest()})
        alternate = self.fixture('/a', 'run')
        alternate['artifact_binding_roots']['source'] = '/a/build/nested'
        with self.assertRaisesRegex(ValueError, 'roots must be separate'):
            self.digest(alternate)
