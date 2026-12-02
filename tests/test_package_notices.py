import hashlib
import json
from pathlib import Path
import os
import runpy
import sys
import tempfile
import unittest
from unittest.mock import patch
import zipfile


MODULE_DIR = Path(__file__).resolve().parents[1] / 'packaging/native-linux'
with patch.object(sys, 'path', [str(MODULE_DIR), *sys.path]):
    MODULE = runpy.run_path(str(MODULE_DIR / 'notices.py'))
generate, verify = MODULE['generate'], MODULE['verify_for_bundle']
sha = lambda data: hashlib.sha256(data).hexdigest()


class PackageNoticeTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.bundle = self.root / 'bundle'; self.bundle.mkdir()
        (self.bundle / 'dla-native-poc').write_bytes(b'fixture executable')
        self.licence = self.root / 'LICENSE'; self.licence.write_bytes(b'Copyright fixture\r\nExact bytes.\n')
        self.application_license = self.root / 'APPLICATION-LICENSE'
        self.application_license.write_bytes(b'MIT License\n\nCopyright fixture application\n')
        self.common = self.root / 'common'; self.common.mkdir()
        (self.common / 'LGPL-2.1').write_bytes(b'Common fixture licence\n')
        self.copyright = self.root / 'copyright'
        self.copyright.write_text('Full text: /usr/share/common-licenses/LGPL-2.1.\n')
        self.output = self.root / 'notices'
        self.inventory = self.root / 'inventory.json'
        self.data = {'schema_version': 1, 'claims': {'completeness': 'complete'},
                     'executable_sha256': sha(b'fixture executable'), 'unresolved': [],
                     'payload': [{'name': 'dla-native-poc', 'sha256': sha(b'fixture executable')}],
                     'embedded_modules': [], 'runtime_scripts': [],
                     'distributions': [{'id': 'fixture@1', 'name': 'fixture', 'version': '1', 'scope': 'shipped',
                                        'license_files': [str(self.licence)],
                                        'license_file_hashes': {str(self.licence): sha(self.licence.read_bytes())}}],
                     'native_packages': [{'id': 'native@1', 'name': 'native', 'version': '1',
                                          'copyright_path': str(self.copyright),
                                          'copyright_sha256': sha(self.copyright.read_bytes())}]}
        self.save()

    def save(self):
        self.inventory.write_text(json.dumps(self.data))

    def generate(self):
        return generate(self.inventory, self.output, '1', self.common,
                        application_license=self.application_license)

    def add_payload(self, name='data.bin', data=b'payload A'):
        (self.bundle / name).write_bytes(data)
        self.data['payload'].append({'name': name, 'sha256': sha(data)})
        self.save()

    def test_exact_texts_referenced_common_licence_and_payload_verify(self):
        result = self.generate()
        self.assertEqual((result['texts'], result['missing_documents']), (3, 0))
        texts = [path.read_bytes() for path in (self.output / 'texts').iterdir()]
        self.assertIn(self.licence.read_bytes(), texts)
        self.assertIn(b'Common fixture licence\n', texts)
        verified = verify(self.output, self.bundle, inventory_path=self.inventory,
                          application_license_path=self.application_license)
        self.assertEqual(verified['payload_files'], 1)
        self.assertEqual(verified['inventory_sha256'], sha(self.inventory.read_bytes()))
        self.assertEqual(verified['application_license_id'], 'MIT')
        self.assertEqual(verified['application_license_sha256'], sha(self.application_license.read_bytes()))
        self.assertFalse(result['license_clearance'])

    def test_source_date_epoch_makes_notice_bytes_repeatable(self):
        second = self.root / 'second-notices'
        with patch.dict(os.environ, {'SOURCE_DATE_EPOCH': '1735689600'}):
            self.generate()
            generate(self.inventory, second, '1', self.common,
                     application_license=self.application_license)
        bom = json.loads((self.output / 'sbom.cdx.json').read_text())
        self.assertEqual(bom['metadata']['timestamp'], '2025-01-01T00:00:00+00:00')
        for path in self.output.rglob('*'):
            if path.is_file():
                self.assertEqual(path.read_bytes(), (second / path.relative_to(self.output)).read_bytes())

    def test_invalid_source_date_epoch_fails_before_creating_notices(self):
        with patch.dict(os.environ, {'SOURCE_DATE_EPOCH': '2025-01-01'}):
            with self.assertRaisesRegex(ValueError, 'SOURCE_DATE_EPOCH'):
                self.generate()
        self.assertFalse(self.output.exists())

    def add_wheel_notice(self):
        wheel = self.root / 'worker.whl'
        licence = b'Exact archived licence\r\n'
        member = 'worker-1.dist-info/licenses/LICENSE'
        with zipfile.ZipFile(wheel, 'w') as archive:
            archive.writestr(member, licence)
        self.data['distributions'].append({
            'id': 'worker@1', 'name': 'worker', 'version': '1', 'scope': 'shipped',
            'wheel_path': str(wheel), 'wheel_sha256': sha(wheel.read_bytes()),
            'wheel_license_files': {member: sha(licence)},
        })
        self.save()
        return wheel, licence

    def test_notice_reads_exact_license_from_worker_wheel(self):
        _, licence = self.add_wheel_notice()
        self.generate()
        index = json.loads((self.output / 'index.json').read_text())
        [name] = index['components']['worker@1']
        self.assertEqual((self.output / name).read_bytes(), licence)

    def test_runtime_notices_exclude_only_unshipped_build_tools(self):
        notice = self.data['distributions'][0]
        notice['scope'] = 'build'
        tool = dict(notice, id='tool@1', name='tool')
        self.data['distributions'].append(tool)
        self.data['payload'][0]['distribution'] = notice['id']
        self.save()

        full = self.root / 'build-notices'
        generate(self.inventory, full, '1', self.common)
        generate(self.inventory, self.output, '1', self.common, runtime_only=True)
        full_index = json.loads((full / 'index.json').read_text())
        runtime = json.loads((self.output / 'index.json').read_text())
        self.assertIn(tool['id'], full_index['components'])
        self.assertNotIn(tool['id'], runtime['components'])
        self.assertIn(notice['id'], runtime['components'])
        self.assertIn('native@1', runtime['components'])
        verify(self.output, self.bundle, inventory_path=self.inventory)

    def test_changed_notice_wheel_is_rejected(self):
        wheel, _ = self.add_wheel_notice()
        with wheel.open('ab') as stream:
            stream.write(b'changed since inventory')
        with self.assertRaisesRegex(ValueError, 'Notice wheel changed since inventory'):
            self.generate()

    def test_inventory_sbom_and_bundle_payloads_match_exactly(self):
        self.add_payload()
        self.generate()
        verified = verify(self.output, self.bundle, inventory_path=self.inventory,
                          application_license_path=self.application_license)
        self.assertEqual(verified['payload_files'], 2)

    def test_coordinated_bundle_and_sbom_change_cannot_bypass_original_inventory(self):
        self.add_payload()
        self.generate()
        changed = b'payload B'
        (self.bundle / 'data.bin').write_bytes(changed)
        bom_path = self.output / 'sbom.cdx.json'
        bom = json.loads(bom_path.read_text())
        component = next(item for item in bom['components'] if item['name'] == 'payload/data.bin')
        component['hashes'] = [{'alg': 'SHA-256', 'content': sha(changed)}]
        bom_path.write_text(json.dumps(bom))
        with self.assertRaisesRegex(ValueError, 'SBOM payload hashes differ from inventory'):
            verify(self.output, self.bundle, inventory_path=self.inventory,
                   application_license_path=self.application_license)

    def test_changed_licence_input_is_rejected(self):
        self.licence.write_text('Changed since inventory')
        with self.assertRaisesRegex(ValueError, 'changed since inventory'):
            self.generate()

    def test_existing_output_is_not_overwritten(self):
        self.generate()
        with self.assertRaises(FileExistsError):
            self.generate()

    def test_changed_payload_is_rejected(self):
        self.generate()
        (self.bundle / 'dla-native-poc').write_bytes(b'different build')
        with self.assertRaisesRegex(ValueError, 'different executable'):
            verify(self.output, self.bundle)

    def test_package_version_must_match_inventory_bound_sbom(self):
        self.generate()
        result = verify(self.output, self.bundle, expected_version='1', inventory_path=self.inventory)
        self.assertEqual(result['application_version'], '1')
        with self.assertRaisesRegex(ValueError, 'version differs from package version'):
            verify(self.output, self.bundle, expected_version='2', inventory_path=self.inventory)

    def test_unresolved_inventory_cannot_be_packaged(self):
        self.data['claims']['completeness'] = 'unresolved'
        self.data['unresolved'] = [{'item': 'payload/mystery',
                                    'reason': 'Payload origin is not authenticated'}]
        self.save()
        self.generate()
        with self.assertRaisesRegex(ValueError, 'unresolved provenance items'):
            verify(self.output, self.bundle, expected_version='1', inventory_path=self.inventory)

    def test_notice_set_cannot_be_reused_after_inventory_changes(self):
        self.generate()
        self.data['distributions'][0]['declared_license'] = 'changed after notices'
        self.save()
        with self.assertRaisesRegex(ValueError, 'different inventory'):
            verify(self.output, self.bundle, expected_version='1', inventory_path=self.inventory)

    def test_application_license_text_and_mit_decision_are_bound(self):
        self.generate()
        self.application_license.write_text('substituted licence text\n')
        with self.assertRaisesRegex(ValueError, 'licence text differs'):
            verify(self.output, self.bundle, expected_version='1', inventory_path=self.inventory,
                   application_license_path=self.application_license)
        self.application_license.write_bytes(b'MIT License\n\nCopyright fixture application\n')
        bom_path = self.output / 'sbom.cdx.json'
        bom = json.loads(bom_path.read_text())
        bom['metadata']['component']['licenses'] = [{'license': {'id': 'Apache-2.0'}}]
        bom_path.write_text(json.dumps(bom))
        with self.assertRaisesRegex(ValueError, 'differs from MIT'):
            verify(self.output, self.bundle, expected_version='1', inventory_path=self.inventory,
                   application_license_path=self.application_license)

    def test_changed_notice_is_rejected(self):
        self.generate()
        next((self.output / 'texts').iterdir()).write_text('replaced')
        with self.assertRaisesRegex(ValueError, 'Notice text changed'):
            verify(self.output, self.bundle)

    def test_unlisted_payload_and_notice_files_are_rejected(self):
        self.generate()
        extra = self.bundle / 'unexpected'
        extra.write_text('extra')
        with self.assertRaisesRegex(ValueError, 'Bundle payload paths differ from SBOM'):
            verify(self.output, self.bundle)
        extra.unlink()
        (self.output / 'unexpected').write_text('extra')
        with self.assertRaisesRegex(ValueError, 'Unlisted notice'):
            verify(self.output, self.bundle)

    def test_escaping_notice_reference_is_rejected(self):
        self.generate()
        path = self.output / 'index.json'; data = json.loads(path.read_text())
        data['texts']['../LICENSE'] = {'sha256': sha(self.licence.read_bytes()), 'bytes': self.licence.stat().st_size}
        path.write_text(json.dumps(data))
        with self.assertRaisesRegex(ValueError, 'Unsafe manifest path'):
            verify(self.output, self.bundle)

    def test_missing_owner_is_not_hidden_in_bom(self):
        self.data['embedded_modules'] = [{'name': 'module', 'container': 'PYZ.pyz', 'distribution': 'unknown@1'}]
        self.save()
        with self.assertRaisesRegex(ValueError, 'missing component'):
            self.generate()
