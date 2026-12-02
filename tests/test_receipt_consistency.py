import hashlib
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest


PACKAGING = Path(__file__).resolve().parents[1] / 'packaging/native-linux'
sys.path.insert(0, str(PACKAGING))
from receipt_consistency import verify_receipt_consistency
from source_snapshot import create_manifest, verify_snapshot
sys.path.pop(0)


class ReceiptConsistencyTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.repo = self.root / 'repo'; self.repo.mkdir()
        subprocess.run(['git', 'init', '-q', str(self.repo)], check=True)
        subprocess.run(['git', '-C', str(self.repo), 'config', 'user.name', 'Fixture'], check=True)
        subprocess.run(['git', '-C', str(self.repo), 'config', 'user.email', 'fixture@example.invalid'], check=True)
        (self.repo / 'app.py').write_text('value = 1\n')
        subprocess.run(['git', '-C', str(self.repo), 'add', '.'], check=True)
        subprocess.run(['git', '-C', str(self.repo), 'commit', '-qm', 'fixture'], check=True)
        self.commit = subprocess.check_output(['git', '-C', str(self.repo), 'rev-parse', 'HEAD'], text=True).strip()
        self.manifest = self.root / 'source-manifest.json'
        self.manifest.write_text(json.dumps(create_manifest(self.repo, self.commit), sort_keys=True) + '\n')
        self.source = self.root / 'source'; self.source.mkdir()
        (self.source / 'app.py').write_text('value = 1\n')
        self.bundle = self.root / 'bundle'; self.bundle.mkdir()
        (self.bundle / 'dla-native-poc').write_bytes(b'frozen executable fixture')
        executable_hash = hashlib.sha256((self.bundle / 'dla-native-poc').read_bytes()).hexdigest()
        self.receipt = self.root / 'build-result.json'
        self.data = {'source_commit': self.commit, 'source_snapshot': str(self.source.resolve()),
                     'source_verification': verify_snapshot(self.repo, self.manifest,
                                                            self.source, self.commit),
                     'executable_sha256': executable_hash,
                     'bundle_policy': {'executable_sha256': executable_hash},
                     'packaging_inputs_sha256': {'build.py': 'a' * 64}}
        self.save()

    def save(self):
        self.receipt.write_text(json.dumps(self.data, sort_keys=True) + '\n')

    def verify(self):
        return verify_receipt_consistency(self.receipt, self.bundle, self.repo,
                                          self.manifest, self.source)

    def test_consistent_receipt_returns_only_bounded_claims(self):
        result = self.verify()
        self.assertTrue(result['receipt_internally_consistent'])
        for claim in ('receipt_authenticated', 'source_to_executable_continuity_verified',
                      'build_execution_verified', 'reproducibility_verified',
                      'packaging_inputs_verified', 'git_signature_verified'):
            self.assertFalse(result[claim])

    def test_uncoordinated_executable_change_rejects(self):
        (self.bundle / 'dla-native-poc').write_bytes(b'unrecorded change')
        with self.assertRaisesRegex(ValueError, 'executable hash is inconsistent'):
            self.verify()

    def test_coordinated_executable_and_receipt_change_is_documented_limit(self):
        changed = b'coordinated replacement'
        (self.bundle / 'dla-native-poc').write_bytes(changed)
        digest = hashlib.sha256(changed).hexdigest()
        self.data['executable_sha256'] = digest
        self.data['bundle_policy']['executable_sha256'] = digest
        self.save()
        result = self.verify()
        self.assertTrue(result['receipt_internally_consistent'])
        self.assertFalse(result['build_execution_verified'])
        self.assertIn('Coordinated executable', result['limitation'])

    def test_changed_source_fields_reject_against_git_root(self):
        self.data['source_verification']['tree'] = 'f' * 40
        self.save()
        with self.assertRaisesRegex(ValueError, 'differ from current Git evidence'):
            self.verify()

    def test_packaging_input_hashes_are_shape_checked_but_not_verified(self):
        self.data['packaging_inputs_sha256'] = {'../escape': 'a' * 64}
        self.save()
        with self.assertRaisesRegex(ValueError, 'Invalid recorded packaging input path'):
            self.verify()
        self.data['packaging_inputs_sha256'] = {'build.py': 'not-a-hash'}
        self.save()
        with self.assertRaisesRegex(ValueError, 'Invalid recorded packaging input hash'):
            self.verify()


if __name__ == '__main__':
    unittest.main()
