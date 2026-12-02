import importlib.util
from pathlib import Path
import unittest

PATH = Path(__file__).resolve().parents[1] / 'packaging/native-linux/runtime_sbom.py'
SPEC = importlib.util.spec_from_file_location('runtime_sbom', PATH)
MODULE = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(MODULE)


class RuntimeSBOMTests(unittest.TestCase):
    def snapshot(self):
        return {'packages': [{'id': 'libone:amd64@1', 'name': 'libone:amd64', 'version': '1'}],
                'files': [{'scope': 'external', 'path': '/usr/lib/libone.so', 'sha256': 'a' * 64,
                           'device': '8:1', 'inode': 123, 'packages': ['libone:amd64@1']},
                          {'scope': 'bundled', 'path': '_internal/library.so'}], 'limitations': []}

    def test_external_files_only_and_scoped_claims(self):
        bom = MODULE.generate(self.snapshot(), 'b' * 64, 'c' * 64)
        self.assertEqual(len(bom['components']), 2)
        refs = {c['bom-ref'] for c in bom['components']} | {bom['metadata']['component']['bom-ref']}
        for item in bom['dependencies']:
            self.assertIn(item['ref'], refs)
            self.assertTrue(set(item['dependsOn']).issubset(refs))
        properties = {p['name']: p['value'] for p in bom['metadata']['properties']}
        self.assertEqual(properties['dla:complete_runtime_inventory'], 'false')
        self.assertEqual(properties['dla:snapshot_sha256'], 'b' * 64)

    def test_unknown_owner_is_not_silently_dropped(self):
        snapshot = self.snapshot()
        snapshot['files'][0]['packages'] = ['missing']
        with self.assertRaisesRegex(ValueError, 'unknown package'):
            MODULE.generate(snapshot, 'b' * 64, 'c' * 64)

    def test_duplicate_file_is_rejected(self):
        snapshot = self.snapshot()
        snapshot['files'].append(snapshot['files'][0])
        with self.assertRaisesRegex(ValueError, 'Duplicate runtime file'):
            MODULE.generate(snapshot, 'b' * 64, 'c' * 64)


if __name__ == '__main__':
    unittest.main()
