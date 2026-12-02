import hashlib
import io
import json
from pathlib import Path
import sys
import tarfile
import tempfile
import unittest

MODULE_DIR = Path(__file__).resolve().parents[1] / 'packaging/native-linux'
sys.path.insert(0, str(MODULE_DIR))
import source_bundle


class SourceBundleTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.archive = self.root / 'certifi-1.tar.gz'
        self.origin = self.root / 'origin.json'
        self.inventory = {'distributions': [{'name': 'certifi', 'version': '1', 'scope': 'shipped',
                          'id': 'certifi@1', 'files': ['certifi.core'],
                          'license_file_hashes': {'LICENSE': hashlib.sha256(b'notice').hexdigest()}}],
                          'payload': [], 'embedded_modules': [{'id': 'certifi.core',
                          'distribution': 'certifi@1', 'wheel_member': 'certifi/core.py',
                          'source_sha256': hashlib.sha256(b'source').hexdigest()}]}
        self.write_archive()

    def write_archive(self, content=b'source', include_source=True):
        with tarfile.open(self.archive, 'w:gz') as tar:
            for name, data in [('LICENSE', b'notice')] + ([('certifi/core.py', content)] if include_source else []):
                member = tarfile.TarInfo('certifi-1/' + name)
                member.size = len(data)
                tar.addfile(member, io.BytesIO(data))
        self.origin.write_text(json.dumps({'version': '1', 'name_on_disk': self.archive.name,
                                'sha256': source_bundle.hash_file(self.archive), 'bytes': self.archive.stat().st_size}))

    def test_exact_source_and_license(self):
        result = source_bundle.certifi_source(self.inventory, self.archive, self.origin)
        self.assertEqual(len(result['inventory_source_files']), 2)

    def test_changed_source_despite_matching_archive_hash(self):
        self.write_archive(b'other')
        with self.assertRaisesRegex(ValueError, 'source bytes differ'):
            source_bundle.certifi_source(self.inventory, self.archive, self.origin)

    def test_missing_source(self):
        self.write_archive(include_source=False)
        with self.assertRaisesRegex(ValueError, 'Missing certifi'):
            source_bundle.certifi_source(self.inventory, self.archive, self.origin)

    def test_companion_roundtrip_and_no_overwrite(self):
        native = self.root / 'native.tar.xz'
        native.write_bytes(b'original source archive')
        manifest = {'inventory_sha256': 'a' * 64, 'sources': [{'archives': [{'name': native.name, 'sha256': source_bundle.hash_file(native),
                                               'bytes': native.stat().st_size}]}]}
        certifi = source_bundle.certifi_source(self.inventory, self.archive, self.origin)
        output = self.root / 'companion.tar'
        result = source_bundle.assemble(manifest, self.root, certifi, self.archive, output)
        self.assertTrue(result['packaged_source_bytes_verified'])
        self.assertEqual(source_bundle.verify_companion(output, 'a' * 64)['source_archives'], 2)
        with self.assertRaisesRegex(ValueError, 'different inventory'):
            source_bundle.verify_companion(output, 'b' * 64)
        with tarfile.open(output) as tar:
            self.assertEqual(tar.extractfile('sources/' + native.name).read(), native.read_bytes())
        with self.assertRaises(FileExistsError):
            source_bundle.assemble(manifest, self.root, certifi, self.archive, output)

    def test_rejects_changed_native_archive(self):
        native = self.root / 'native.tar.xz'
        native.write_bytes(b'changed')
        manifest = {'sources': [{'archives': [{'name': native.name, 'sha256': '0' * 64, 'bytes': 7}]}]}
        with self.assertRaisesRegex(ValueError, 'changed before packaging'):
            source_bundle.assemble(manifest, self.root, json.loads(self.origin.read_text()), self.archive, self.root / 'out.tar')


if __name__ == '__main__':
    unittest.main()
