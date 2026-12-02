"""Offline trust-boundary fixtures; mock gpgv, verify actual SHA256 bytes."""
import hashlib
import gzip
import importlib.util
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch


SPEC = importlib.util.spec_from_file_location('native_sources', Path(__file__).resolve().parents[1] /
                                            'packaging/native-linux/sources.py')
sources = importlib.util.module_from_spec(SPEC)
with patch.object(sys, 'path', [str(Path(SPEC.origin).parent), *sys.path]):
    SPEC.loader.exec_module(sources)


def checksum(name, data):
    return f' {hashlib.sha256(data).hexdigest()} {len(data)} {name}\n'


class PackageSourcesTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.lists = self.root / 'lists'; self.lists.mkdir()
        self.archives = self.root / 'archives'; self.archives.mkdir()
        self.inventory = self.root / 'inventory.json'
        self.inventory.write_text(json.dumps({'schema_version': 1, 'native_packages': [
            {'source_name': 'fixture', 'source_version': '1:2.0-1'},
            {'source_name': 'fixture', 'source_version': '1:2.0-1'}]}))
        self.keyring = self.root / 'keyring.gpg'; self.keyring.write_bytes(b'fixture trust anchor')
        self.prefix = 'archive.ubuntu.com_ubuntu_dists_noble_'
        self.release = self.lists / (self.prefix + 'InRelease')
        self.release.write_bytes(b'signed release fixture')
        self.index = self.lists / (self.prefix + 'main_source_Sources')
        self.files = {'fixture_2.0.orig.tar.xz': b'upstream source',
                      'fixture_2.0-1.debian.tar.xz': b'debian changes'}
        self.dsc_identity = 'Source: fixture\nVersion: 1:2.0-1\n'
        self.write_dsc()
        self.extra_records = ''
        self.directory = 'pool/main/f/fixture'
        self.refresh_index()
        self.gpgv = patch.object(sources.subprocess, 'run', side_effect=self.signed_release)
        self.gpgv.start(); self.addCleanup(self.gpgv.stop)

    def write_dsc(self, member_override=None):
        members = {name: data for name, data in self.files.items() if not name.endswith('.dsc')}
        hashes = member_override if member_override is not None else ''.join(
            checksum(name, data) for name, data in sorted(members.items()))
        self.files['fixture_2.0-1.dsc'] = (self.dsc_identity + 'Checksums-Sha256:\n' + hashes).encode()

    def refresh_index(self):
        for name, data in self.files.items():
            (self.archives / name).write_bytes(data)
        self.record = ('Package: fixture\nVersion: 1:2.0-1\nDirectory: ' + self.directory +
                       '\nChecksums-Sha256:\n' + ''.join(checksum(name, data)
                                                       for name, data in sorted(self.files.items())))
        self.index.write_text(self.record + '\n' + self.extra_records)

    def signed_release(self, args, **kwargs):
        self.assertEqual(args[0], 'gpgv')
        self.assertIn('--keyring', args)
        self.assertTrue(kwargs['capture_output'])
        release_path = self.index.name[len(self.prefix):].replace('_', '/')
        release = ('Origin: Ubuntu\nSuite: noble\nSHA256:\n' + checksum(
            release_path, self.index.read_bytes()) + checksum('main/dep11/icons-128x128@2.tar', b'icons'))
        return subprocess.CompletedProcess(args, 0, release.encode(), b'[GNUPG:] VALIDSIG ABCDEF123456 ')

    def verify(self):
        return sources.verify(self.inventory, self.lists, self.archives, self.keyring)

    def test_exact_identity_deduplicated_and_manifest_sanitized(self):
        result = self.verify()
        self.assertEqual(result['inventory_sha256'], hashlib.sha256(self.inventory.read_bytes()).hexdigest())
        self.assertEqual(len(result['sources']), 1)
        source = result['sources'][0]
        self.assertEqual((source['name'], source['version']), ('fixture', '1:2.0-1'))
        self.assertTrue(source['dsc_payload_sha256_verified'])
        self.assertEqual(len(source['archives']), 3)
        for archive in source['archives']:
            self.assertEqual(archive['url'], 'https://archive.ubuntu.com/ubuntu/pool/main/f/fixture/' + archive['name'])
            self.assertEqual(archive['bytes'], len(self.files[archive['name']]))
        self.assertNotIn(str(self.root), json.dumps(result))
        self.assertFalse(result['claims']['license_clearance'])

    def test_equivalent_repeated_records_are_allowed(self):
        self.extra_records = self.record
        self.refresh_index()
        self.assertEqual(len(self.verify()['sources']), 1)

    def test_signed_compressed_source_index_supported(self):
        data = self.index.read_bytes()
        self.index.unlink()
        self.index = self.index.with_name(self.index.name + '.gz')
        self.index.write_bytes(gzip.compress(data))
        self.assertEqual(len(self.verify()['sources']), 1)

    def test_conflicting_source_records_rejected(self):
        self.extra_records = self.record.replace('pool/main/f/fixture', 'pool/main/other')
        self.refresh_index()
        with self.assertRaisesRegex(ValueError, 'Conflicting source records'):
            self.verify()

    def test_signature_failure_is_fatal(self):
        with patch.object(sources.subprocess, 'run', return_value=subprocess.CompletedProcess([], 1, b'', b'BADSIG')):
            with self.assertRaisesRegex(ValueError, 'gpgv failed'):
                self.verify()

    def test_success_exit_without_validsig_is_fatal(self):
        with patch.object(sources.subprocess, 'run', return_value=subprocess.CompletedProcess([], 0, b'', b'')):
            with self.assertRaisesRegex(ValueError, 'gpgv failed'):
                self.verify()

    def test_changed_index_not_authenticated(self):
        signed = self.signed_release(['gpgv', '--keyring'], capture_output=True)
        self.index.write_bytes(self.index.read_bytes() + b'\n')
        with patch.object(sources.subprocess, 'run', return_value=signed):
            with self.assertRaisesRegex(ValueError, 'Index SHA256/size mismatch'):
                self.verify()

    def test_wrong_archive_bytes_rejected(self):
        (self.archives / 'fixture_2.0.orig.tar.xz').write_bytes(b'wrong')
        with self.assertRaisesRegex(ValueError, 'Archive SHA256/size mismatch'):
            self.verify()

    def test_missing_archive_rejected(self):
        (self.archives / 'fixture_2.0.orig.tar.xz').unlink()
        with self.assertRaisesRegex(ValueError, 'Missing input'):
            self.verify()

    def test_unlisted_archive_rejected(self):
        (self.archives / 'unlisted').write_bytes(b'extra')
        with self.assertRaisesRegex(ValueError, 'Archive set differs'):
            self.verify()

    def test_symlink_archive_rejected(self):
        archive = self.archives / 'fixture_2.0.orig.tar.xz'
        archive.unlink(); archive.symlink_to(self.keyring)
        with self.assertRaisesRegex(ValueError, 'Symlink input'):
            self.verify()

    def test_symlink_ancestor_rejected(self):
        link = self.root / 'alias'; link.symlink_to(self.archives, target_is_directory=True)
        with self.assertRaisesRegex(ValueError, 'Symlink input'):
            sources.verify(self.inventory, self.lists, link, self.keyring)

    def test_wrong_exact_version_is_not_substituted(self):
        self.inventory.write_text(self.inventory.read_text().replace('1:2.0-1', '1:2.0-2'))
        with self.assertRaisesRegex(ValueError, 'No authenticated exact source'):
            self.verify()

    def test_missing_inventory_source_identity_rejected(self):
        self.inventory.write_text(json.dumps({'schema_version': 1, 'native_packages': [{}]}))
        with self.assertRaisesRegex(ValueError, 'source_name'):
            self.verify()

    def test_dsc_identity_is_checked_even_when_archive_hash_matches(self):
        self.dsc_identity = 'Source: different\nVersion: 1:2.0-1\n'
        self.write_dsc(); self.refresh_index()
        with self.assertRaisesRegex(ValueError, 'DSC identity mismatch'):
            self.verify()

    def test_dsc_member_hashes_and_member_set_are_checked(self):
        for members in (' ' + '0' * 64 + ' 15 fixture_2.0.orig.tar.xz\n',
                        checksum('extra.tar.xz', b'extra')):
            with self.subTest(members=members):
                self.write_dsc(members); self.refresh_index()
                with self.assertRaisesRegex(ValueError, 'DSC member SHA256/size mismatch'):
                    self.verify()

    def test_signed_dsc_framing_supported(self):
        self.files['fixture_2.0-1.dsc'] = (b'-----BEGIN PGP SIGNED MESSAGE-----\nHash: SHA256\n\n' +
                                          self.files['fixture_2.0-1.dsc'] +
                                          b'\n-----BEGIN PGP SIGNATURE-----\nfixture\n-----END PGP SIGNATURE-----\n')
        self.refresh_index()
        self.assertTrue(self.verify()['sources'][0]['dsc_payload_sha256_verified'])

    def test_source_directory_traversal_rejected(self):
        for directory in ('../outside', '/absolute', 'pool/../outside', 'pool/%2e%2e/outside', 'pool//outside'):
            with self.subTest(directory=directory):
                self.directory = directory; self.refresh_index()
                with self.assertRaisesRegex(ValueError, 'Unsafe archive path'):
                    self.verify()

    def test_checksum_basename_traversal_rejected(self):
        self.index.write_text(self.record.replace('fixture_2.0.orig.tar.xz', '../outside'))
        with self.assertRaisesRegex(ValueError, 'Unsafe archive'):
            self.verify()

    def test_unassociated_source_index_rejected(self):
        (self.lists / 'untrusted_main_source_Sources').write_text(self.record)
        with self.assertRaisesRegex(ValueError, 'Unauthenticated source index'):
            self.verify()

    def test_duplicate_checksum_field_rejected(self):
        self.index.write_text(self.record + 'Checksums-Sha256:\n')
        with self.assertRaisesRegex(ValueError, 'duplicate control field'):
            self.verify()


if __name__ == '__main__':
    unittest.main()
