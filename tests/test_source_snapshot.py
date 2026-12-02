import json
import os
from pathlib import Path
import runpy
import subprocess
import tempfile
import unittest


MODULE = runpy.run_path(str(Path(__file__).resolve().parents[1] /
                            'packaging/native-linux/source_snapshot.py'))
create_manifest = MODULE['create_manifest']
verify_snapshot = MODULE['verify_snapshot']


class SourceSnapshotTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.repo = self.root / 'repo'; self.repo.mkdir()
        subprocess.run(['git', 'init', '-q', str(self.repo)], check=True)
        subprocess.run(['git', '-C', str(self.repo), 'config', 'user.name', 'Fixture'], check=True)
        subprocess.run(['git', '-C', str(self.repo), 'config', 'user.email', 'fixture@example.invalid'], check=True)
        (self.repo / 'plain.txt').write_text('committed\n')
        executable = self.repo / 'run.sh'; executable.write_text('#!/bin/sh\nexit 0\n'); executable.chmod(0o755)
        os.symlink('plain.txt', self.repo / 'linked')
        subprocess.run(['git', '-C', str(self.repo), 'add', '.'], check=True)
        subprocess.run(['git', '-C', str(self.repo), 'commit', '-qm', 'fixture'], check=True)
        self.commit = subprocess.check_output(['git', '-C', str(self.repo), 'rev-parse', 'HEAD'], text=True).strip()
        self.manifest = self.root / 'manifest.json'
        self.save_manifest(create_manifest(self.repo, self.commit))
        self.snapshot = self.root / 'snapshot'; self.snapshot.mkdir()
        (self.snapshot / 'plain.txt').write_text('committed\n')
        copied = self.snapshot / 'run.sh'; copied.write_text('#!/bin/sh\nexit 0\n'); copied.chmod(0o755)
        os.symlink('plain.txt', self.snapshot / 'linked')

    def save_manifest(self, document):
        self.manifest.write_text(json.dumps(document, sort_keys=True) + '\n')

    def test_explicit_git_objects_bind_exact_snapshot(self):
        result = verify_snapshot(self.repo, self.manifest, self.snapshot, self.commit)
        self.assertTrue(result['snapshot_exact'])
        self.assertFalse(result['git_signature_verified'])
        self.assertIn('local Git objects only', result['trust_limit'])

    def test_altered_manifest_and_snapshot_cannot_keep_commit_claim(self):
        document = json.loads(self.manifest.read_text())
        record = next(item for item in document['files'] if item['path'] == 'plain.txt')
        changed = b'coordinated alteration\n'
        import hashlib
        record.update(bytes=len(changed), sha256=hashlib.sha256(changed).hexdigest())
        self.save_manifest(document)
        (self.snapshot / 'plain.txt').write_bytes(changed)
        with self.assertRaisesRegex(ValueError, 'differs from explicit Git trust root'):
            verify_snapshot(self.repo, self.manifest, self.snapshot, self.commit)

    def test_empty_dot_special_manifest_entries_reject(self):
        original = json.loads(self.manifest.read_text())
        for name in ('', '.'):
            document = json.loads(json.dumps(original))
            document['files'][0]['path'] = name
            self.save_manifest(document)
            with self.assertRaisesRegex(ValueError, 'Unsafe source path'):
                verify_snapshot(self.repo, self.manifest, self.snapshot, self.commit)
        document = json.loads(json.dumps(original))
        document['files'][0]['mode'] = '160000'
        self.save_manifest(document)
        with self.assertRaisesRegex(ValueError, 'Unsupported source manifest mode'):
            verify_snapshot(self.repo, self.manifest, self.snapshot, self.commit)

    def test_special_snapshot_entry_rejects(self):
        os.mkfifo(self.snapshot / 'pipe')
        with self.assertRaisesRegex(ValueError, 'paths differ'):
            verify_snapshot(self.repo, self.manifest, self.snapshot, self.commit)

    def test_gitlink_and_escaping_symlink_reject_at_manifest_creation(self):
        subprocess.run(['git', '-C', str(self.repo), 'update-index', '--add', '--cacheinfo',
                        f'160000,{self.commit},vendor'], check=True)
        subprocess.run(['git', '-C', str(self.repo), 'commit', '-qm', 'gitlink'], check=True)
        special = subprocess.check_output(['git', '-C', str(self.repo), 'rev-parse', 'HEAD'], text=True).strip()
        with self.assertRaisesRegex(ValueError, 'Unsupported special Git tree entry'):
            create_manifest(self.repo, special)
        subprocess.run(['git', '-C', str(self.repo), 'reset', '--hard', '-q', self.commit], check=True)
        (self.repo / 'linked').unlink(); os.symlink('../outside', self.repo / 'linked')
        subprocess.run(['git', '-C', str(self.repo), 'add', 'linked'], check=True)
        subprocess.run(['git', '-C', str(self.repo), 'commit', '-qm', 'unsafe link'], check=True)
        unsafe = subprocess.check_output(['git', '-C', str(self.repo), 'rev-parse', 'HEAD'], text=True).strip()
        with self.assertRaisesRegex(ValueError, 'escapes snapshot'):
            create_manifest(self.repo, unsafe)

    def test_broken_or_indirect_outside_snapshot_symlink_reject(self):
        (self.snapshot / 'linked').unlink(); os.symlink('missing', self.snapshot / 'linked')
        with self.assertRaisesRegex(ValueError, 'broken or cyclic'):
            verify_snapshot(self.repo, self.manifest, self.snapshot, self.commit)
        (self.snapshot / 'linked').unlink(); os.symlink('hop', self.snapshot / 'linked')
        os.symlink(self.root / 'outside', self.snapshot / 'hop')
        (self.root / 'outside').write_text('outside')
        with self.assertRaisesRegex(ValueError, 'paths differ|outside snapshot'):
            verify_snapshot(self.repo, self.manifest, self.snapshot, self.commit)


if __name__ == '__main__':
    unittest.main()
