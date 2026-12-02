import hashlib
import io
import json
from pathlib import Path
import runpy
import shutil
import subprocess
import sys
import tarfile
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch


PACKAGING = Path(__file__).resolve().parents[1] / 'packaging/native-linux'
with patch.object(sys, 'path', [str(PACKAGING), *sys.path]):
    VERIFIER = runpy.run_path(str(PACKAGING / 'verify_candidate.py'))
    REVIEW = runpy.run_path(str(PACKAGING / 'prepare_release_review.py'))
    GALLERY_DEB = runpy.run_path(str(PACKAGING / 'make_gallery_deb.py'))
verify_extraction = VERIFIER['verify_extraction']
verify_source_path_prefixes = VERIFIER['verify_source_path_prefixes']


class GalleryDebTests(unittest.TestCase):
    def test_unpack_checks_modes_and_bytes_before_packaging(self):
        payload = b'private trial fixture'
        files = {name: {'bytes': len(payload), 'sha256': hashlib.sha256(payload).hexdigest()}
                 for name in GALLERY_DEB['REQUIRED']}
        for node_mode in (0o755, 0o644):
            with TemporaryDirectory() as tmp:
                root = Path(tmp)
                archive = root / 'runtime.tar.gz'
                with tarfile.open(archive, 'w:gz') as bundle:
                    for name in sorted(files):
                        entry = tarfile.TarInfo(name)
                        entry.mode = 0o755 if name in GALLERY_DEB['EXECUTABLES'] else 0o644
                        if name == 'node':
                            entry.mode = node_mode
                        entry.size = len(payload)
                        bundle.addfile(entry, io.BytesIO(payload))
                if node_mode == 0o644:
                    with self.assertRaisesRegex(ValueError, 'mode or size'):
                        GALLERY_DEB['unpack'](archive, root / 'runtime', files)
                else:
                    GALLERY_DEB['unpack'](archive, root / 'runtime', files)
                    node = root / 'runtime/node'
                    self.assertEqual(node.read_bytes(), payload)
                    self.assertEqual(node.stat().st_mode & 0o777, 0o755)
                    wrong = dict(files, node={'bytes': len(payload), 'sha256': '0' * 64})
                    with self.assertRaisesRegex(ValueError, 'Changed bytes'):
                        GALLERY_DEB['unpack'](archive, root / 'other', wrong)


class ReleaseReviewEvidenceTests(unittest.TestCase):
    def setUp(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.archive = Path(temporary.name) / 'python-sources.tar'
        self.identity = {'version': 'fixture', 'source_commit': 'a' * 40}
        self.artifacts = {'debian_package': 'b' * 64, 'application_source': 'c' * 64}
        self.source = b'verified source fixture'
        self.embedded = {
            'candidate': self.identity, 'artifacts': self.artifacts,
            'license_clearance': False, 'published': False, 'python_source_archives_verified': 1,
            'python_sources': {'fixture': {'filename': 'fixture.tar.gz', 'bytes': len(self.source),
                                           'sha256': hashlib.sha256(self.source).hexdigest()}},
        }

    def test_installed_browser_deb_requires_exact_lifecycle_bytes(self):
        package = self.archive.with_name('downloadanything-gallery_159.0.8154.6-1_amd64.deb')
        package.write_bytes(b'browser fixture')
        browser = {'version': '159.0.8154.6-1', 'sha256': hashlib.sha256(package.read_bytes()).hexdigest()}
        lifecycle = {'environment': {'installed_browser_debian': browser},
                     'package_lifecycle': {'browser_companion_installed_and_purged': True}}
        verify = REVIEW['verify_installed_browser']
        verify(package, lifecycle)
        package.write_bytes(b'modified fixture')
        with self.assertRaisesRegex(ValueError, 'lifecycle receipt'):
            verify(package, lifecycle)

    def test_nested_wayland_receipt_uses_exact_debian_and_serial_hash(self):
        root = self.archive.parent
        name = 'research/accessibility/wayland.json'
        path = root / name
        path.parent.mkdir(parents=True)
        native = {'dla_version': self.identity['version'], 'dla_deb_sha256': self.artifacts['debian_package'],
                  'dla_executable_sha256': 'c' * 64, 'installed_dla_payload_entries_verified': 2}
        proof = {'installed_wayland': native, 'evidence_sha256': {'successful_serial_log': 'd' * 64}}
        path.write_text(json.dumps(proof))
        verify = REVIEW['verify_installed_evidence']
        verify(root, [name], self.identity, self.artifacts['debian_package'])
        with self.assertRaisesRegex(ValueError, 'exact Debian candidate'):
            verify(root, [name], self.identity, 'e' * 64)

    def build_companion(self, member_bytes):
        with tarfile.open(self.archive, 'w') as bundle:
            for name, data in (('source-audit.json', json.dumps(self.embedded).encode()),
                               ('sources/fixture.tar.gz', member_bytes)):
                member = tarfile.TarInfo(name)
                member.size = len(data)
                bundle.addfile(member, io.BytesIO(data))
        return self.embedded | {'private_python_source_companion_sha256':
                                hashlib.sha256(self.archive.read_bytes()).hexdigest()}

    def test_sources_bind_the_candidate_and_each_archive_member(self):
        verify = REVIEW['verify_python_sources']
        receipt = self.build_companion(self.source)
        verify(self.archive, receipt, self.identity, self.artifacts)
        with self.assertRaisesRegex(ValueError, 'does not match the candidate'):
            verify(self.archive, receipt, self.identity | {'version': 'other'}, self.artifacts)
        corrupted = self.build_companion(self.source[:-1] + b'!')
        with self.assertRaisesRegex(ValueError, 'member differs'):
            verify(self.archive, corrupted, self.identity, self.artifacts)

    def test_browser_receipt_binds_source_archive_and_debian(self):
        verify = REVIEW['verify_browser_evidence']
        receipt = {'candidate': self.identity['version'],
                   'application_source_commit': self.identity['source_commit'],
                   'application_source_archive_sha256': self.artifacts['application_source'],
                   'matched_debian_sha256': self.artifacts['debian_package'],
                   'installed_desktop_executed': False, 'tcp_loopback_exercised': True,
                   'serial_log_sha256': 'd' * 64}
        verify(receipt, self.identity, self.artifacts)
        with self.assertRaisesRegex(ValueError, 'does not identify the exact candidate'):
            verify(receipt | {'matched_debian_sha256': 'e' * 64}, self.identity, self.artifacts)

    def test_dynamic_trial_binds_launcher_archive_inventory_and_installed_evidence(self):
        root = self.archive.parent
        digest = lambda path: hashlib.sha256(path.read_bytes()).hexdigest()
        package = root / 'downloadanything_fixture_amd64.deb'
        package.write_bytes(b'signed candidate fixture')
        launcher = root / 'probar.sh'
        launcher.write_text('trial launcher')
        archive_path = root / REVIEW['DYNAMIC_ARCHIVE']
        index = root / REVIEW['DYNAMIC_INVENTORY']
        proof = root / REVIEW['DYNAMIC_EVIDENCE']
        versions = {'browser': '159.0.8154.6', 'playwright': '1.65.1', 'node': 'v24.22.3'}
        expected = b'known executable fixture'
        notices = {name: b'license' for name in REVIEW['DYNAMIC_NOTICES']}

        def stage(body):
            with tarfile.open(archive_path, 'w:gz') as bundle:
                for name, data in (notices | {'node': body}).items():
                    member = tarfile.TarInfo(name)
                    member.size = len(data)
                    bundle.addfile(member, io.BytesIO(data))
            inventory = {name: {'bytes': len(data), 'sha256': hashlib.sha256(data).hexdigest()}
                         for name, data in (notices | {'node': expected}).items()}
            index.write_text(json.dumps(versions | {'runtime_sha256': digest(archive_path), 'files': inventory}))
            proof.write_text(json.dumps(versions | {
                'runtime_sha256': digest(archive_path), 'per_file_inventory_sha256': digest(index),
                'launcher_sha256': digest(launcher), 'runtime_files_sha256_checked': len(inventory),
                'debian_package_unchanged_from_integration69': True, 'published': False,
                'browser_matches_playwright_browsers_json': True,
                'native_install': {'dla_version': 'fixture', 'dla_deb_sha256': digest(package),
                                   'gdk_backend': 'wayland', 'sandboxed_renderer_on_both_launches': True,
                                   'public_gallery': {'library_entry_and_bytes_restored': True}},
            }))
            (root / 'SHA256SUMS').write_text(f'{digest(package)}  {package.name}\n'
                                           f'{digest(archive_path)}  {archive_path.name}\n')

        verify = REVIEW['verify_dynamic_trial']
        stage(expected)
        verify(root, self.identity, digest(package))
        launcher.write_text('different launcher')
        with self.assertRaisesRegex(ValueError, 'Wayland evidence'):
            verify(root, self.identity, digest(package))
        stage(expected + b'altered')
        with self.assertRaisesRegex(ValueError, 'verified inventory'):
            verify(root, self.identity, digest(package))

    def gallery_lifecycle_fixture(self):
        return {
            **self.identity, 'package_sha256': self.artifacts['debian_package'],
            'published': False, 'from_version': 'previous-fixture',
            'from_package_sha256': 'd' * 64, 'serial_log_sha256': 'e' * 64,
            'environment': {'gdk_backend': 'wayland', 'network_link_down_during_upgrade_and_purge': True},
            'state': {'database_integrity': 'ok', 'database_sha256_at_purge': 'f' * 64,
                      'gallery_jobs': 1, 'files': {'fixture.txt': {'bytes': 3, 'sha256': '1' * 64}}},
            'package_lifecycle': dict.fromkeys((
                'clean_install_of_previous_candidate', 'upgrade_preserved_database_and_files_byte_for_byte',
                'upgraded_library_reopened_offline', 'candidate_purged',
                'purge_preserved_database_and_files_byte_for_byte'), True),
        }

    def test_gallery_lifecycle_and_rebuild_match_the_candidate(self):
        receipt = self.gallery_lifecycle_fixture()
        identity = self.identity
        artifacts = self.artifacts
        comparison = {
            'candidate': identity, 'artifact_hashes_match': True,
            'artifacts': {key: {'left_sha256': value, 'right_sha256': value, 'match': True}
                          for key, value in artifacts.items()},
        }
        verify = REVIEW['verify_lifecycle']
        verify(receipt, identity, artifacts['debian_package'])
        REVIEW['verify_rebuild'](comparison, identity, artifacts)
        REVIEW['verify_rebuild']({'comparison': comparison}, identity, artifacts)
        with self.assertRaisesRegex(ValueError, 'does not match the candidate'):
            verify(receipt, identity | {'source_commit': 'd' * 40}, artifacts['debian_package'])
        receipt['package_lifecycle']['upgraded_library_reopened_offline'] = False
        with self.assertRaisesRegex(ValueError, 'does not match the candidate'):
            verify(receipt, identity, artifacts['debian_package'])

    def test_index_lifecycle_binds_rollback_to_the_prior_package_and_same_state(self):
        record = self.gallery_lifecycle_fixture()
        identity = {'version': record['version'], 'source_commit': record['source_commit']}
        baseline = {'logical_sha256': 'a' * 64, 'files': len(record['state']['files']),
                    'files_tree_live_present': False, 'selected': 3, 'user_version': 4}
        indexed = baseline | {'files_tree_live_present': True}
        record['database_index_upgrade'] = {
            'before': baseline, 'after': indexed, 'after_rollback': indexed.copy(),
            'pre_index_backup_verified': True, 'rollback_version': record['from_version'],
            'rollback_package_sha256': record['from_package_sha256'],
        }
        verify = REVIEW['verify_lifecycle']
        verify(record, identity, record['package_sha256'])
        record['database_index_upgrade']['after_rollback']['selected'] = 2
        with self.assertRaisesRegex(ValueError, 'differs from the original library'):
            verify(record, identity, record['package_sha256'])

    def test_already_indexed_library_must_survive_package_rollback(self):
        record = self.gallery_lifecycle_fixture()
        identity = {'version': record['version'], 'source_commit': record['source_commit']}
        indexed = {'logical_sha256': 'b' * 64, 'files': len(record['state']['files']),
                   'files_tree_live_present': True, 'selected': 3, 'user_version': 4}
        record['indexed_library_rollback'] = {
            'before': indexed, 'after_upgrade': indexed.copy(), 'after_rollback': indexed.copy(),
            'backup_verified': True, 'library_reopened_offline': True, 'version': record['from_version'],
            'package_sha256': record['from_package_sha256'],
        }
        verify = REVIEW['verify_lifecycle']
        verify(record, identity, record['package_sha256'])
        with self.assertRaisesRegex(ValueError, 'Conflicting library rollback evidence'):
            verify(record | {'database_index_upgrade': {}}, identity, record['package_sha256'])
        record['indexed_library_rollback']['after_rollback']['selected'] = 2
        with self.assertRaisesRegex(ValueError, 'differs after upgrade or rollback'):
            verify(record, identity, record['package_sha256'])


class SourcePathCheckTests(unittest.TestCase):
    def test_reports_bounded_coverage_for_a_clean_source(self):
        with TemporaryDirectory() as temporary:
            root = Path(temporary)
            (root / 'module.py').touch()
            (root / 'alias.py').symlink_to('module.py')
            paths = ['/home/private-fixture/', '/media/private-fixture/']
            self.assertEqual(verify_source_path_prefixes(root, paths),
                             {'entries_checked': 2, 'prefixes_checked': 2, 'matches': 0})

    def test_finds_a_private_prefix_across_binary_reads_without_printing_it(self):
        with TemporaryDirectory() as temporary:
            root = Path(temporary)
            prefix = '/home/private-fixture/'
            (root / 'asset.bin').write_bytes(b'\0' * (128 * 1024 - 3) + prefix.encode())
            (root / 'alias').symlink_to(prefix + 'elsewhere')
            with self.assertRaisesRegex(ValueError, 'found in 2 entries') as failure:
                verify_source_path_prefixes(root, [prefix])
            self.assertNotIn(prefix, str(failure.exception))


class CandidateVerificationTests(unittest.TestCase):
    def setUp(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        root = Path(temporary.name)
        self.bundle = root / 'bundle'
        self.snapshot = root / 'snapshot'
        self.extracted = root / 'extracted'
        self.runtime = self.extracted / 'opt/downloadanything'
        self.doc = self.extracted / 'usr/share/doc/downloadanything'
        self.notices = root / 'notices'
        self.companion = root / 'sources.tar'
        self.companion.write_bytes(b'component-source fixture')
        self.receipt = {'filename': self.companion.name,
                        'sha256': hashlib.sha256(self.companion.read_bytes()).hexdigest()}
        static = self.bundle / '_internal/drive_downloader/static'
        static.mkdir(parents=True)
        (static / 'app.js').write_text('fixture')
        shutil.copytree(static, self.snapshot / 'drive_downloader/static')
        (self.snapshot / 'LICENSE').write_text('fixture')
        (self.bundle / 'dla-native-poc').write_bytes(b'executable fixture')
        (self.bundle / 'dla-native-poc').chmod(0o755)
        shutil.copytree(self.bundle, self.runtime)
        self.notices.mkdir()
        (self.notices / 'sbom.cdx.json').write_text('{}')
        shutil.copytree(self.notices, self.runtime / 'THIRD-PARTY-NOTICES')
        shutil.copytree(self.notices, self.doc)
        for directory in (self.runtime, self.doc):
            (directory / 'LICENSE').write_text('fixture')
            (directory / 'SOURCE-COMPANION.txt').write_text('fixture')
            (directory / 'SOURCE-COMPANION.json').write_text(json.dumps(self.receipt))

    def verify(self):
        return verify_extraction(self.bundle, self.extracted, self.snapshot,
                                 self.notices, self.companion, self.receipt)

    def test_exact_extracted_runtime_reports_counts(self):
        result = self.verify()
        self.assertEqual((result['payload_entries'], result['ui_assets']), (2, 1))

    def test_extra_runtime_entry_and_mode_change_are_rejected(self):
        extra = self.runtime / 'unlisted'
        extra.touch()
        with self.assertRaisesRegex(ValueError, 'Extracted runtime'):
            self.verify()
        extra.unlink()
        (self.runtime / 'dla-native-poc').chmod(0o644)
        with self.assertRaisesRegex(ValueError, 'Extracted runtime'):
            self.verify()

    def test_both_copies_of_the_application_licence_are_checked(self):
        for directory in (self.doc, self.runtime):
            with self.subTest(directory=directory.name):
                path = directory / 'LICENSE'
                path.write_text('different')
                with self.assertRaisesRegex(ValueError, 'Extracted application licence'):
                    self.verify()
                path.write_text('fixture')

    def test_both_copies_of_notices_and_component_receipt_are_checked(self):
        (self.doc / 'sbom.cdx.json').write_text('different')
        with self.assertRaisesRegex(ValueError, 'Extracted notices'):
            self.verify()
        (self.doc / 'sbom.cdx.json').write_text('{}')
        self.companion.write_bytes(b'different')
        with self.assertRaisesRegex(ValueError, 'Extracted source receipt'):
            self.verify()


class CompareCandidateTests(unittest.TestCase):
    def setUp(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        root = Path(temporary.name)
        self.left, self.right = root / 'left', root / 'right'
        self.package = 'build-a/dla-native-poc_1.0_amd64.deb'
        self.companion = 'dla-1.0-component-sources.tar'
        self.sbom = 'build-a/notices/sbom.cdx.json'
        self.write_candidate(self.left)
        self.write_candidate(self.right)

    def write_candidate(self, root, package=b'package', commit='a' * 40, package_name=None):
        def artifact(relative, data):
            path = root / relative
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(data)
            return hashlib.sha256(data).hexdigest()

        relative = f'build-a/{package_name}_1.0_amd64.deb' if package_name else self.package
        receipt = {
            'candidate_verified': True, 'version': '1.0', 'source_commit': commit,
            'source_tree': 'b' * 40, 'source_date_epoch': 123,
            'package': relative, 'package_sha256': artifact(relative, package),
            'component_source_companion': self.companion,
            'component_sources_sha256': artifact(self.companion, b'companion'),
            'source_tar_sha256': artifact('source.tar', b'source'),
            'source_manifest_sha256': artifact('source-manifest.json', b'manifest'),
            'sbom': {'schema_valid': True, 'sbom_sha256': artifact(self.sbom, b'sbom')},
        }
        if package_name is not None:
            receipt['package_name'] = package_name
        (root / 'candidate-verified.json').write_text(json.dumps(receipt))

    def run_comparison(self, right=None):
        script = Path(__file__).resolve().parents[1] / 'packaging/native-linux/compare_candidates.py'
        return subprocess.run([sys.executable, '-B', script, self.left, right or self.right],
                              capture_output=True, text=True, timeout=10)

    def test_comparison_checks_all_five_artifacts(self):
        result = self.run_comparison()
        self.assertEqual(result.returncode, 0, result.stderr)
        report = json.loads(result.stdout)
        self.assertTrue(report['artifact_hashes_match'])
        self.assertEqual(set(report['artifacts']), {
            'debian_package', 'component_sources', 'application_source', 'source_manifest', 'sbom',
        })

    def test_new_package_identity_is_verified_and_distinct_from_legacy(self):
        self.write_candidate(self.right, package_name='downloadanything')
        self.assertIn('identify different sources', self.run_comparison().stderr)
        self.write_candidate(self.left, package_name='downloadanything')
        result = self.run_comparison()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout)['candidate']['package_name'], 'downloadanything')
        self.write_candidate(self.right, package_name='unrelated')
        self.assertIn('Unknown Debian package name', self.run_comparison().stderr)

    def test_comparison_reports_only_the_differing_package(self):
        self.write_candidate(self.right, package=b'different')
        result = self.run_comparison()
        self.assertEqual(result.returncode, 1, result.stderr)
        report = json.loads(result.stdout)
        self.assertFalse(report['artifact_hashes_match'])
        self.assertEqual([name for name, record in report['artifacts'].items() if not record['match']],
                         ['debian_package'])

    def test_file_that_disagrees_with_its_receipt_is_rejected(self):
        (self.right / self.sbom).write_text('changed after verification')
        result = self.run_comparison()
        self.assertEqual(result.returncode, 1)
        self.assertIn('Artifact differs from its verification receipt', result.stderr)
        self.assertEqual(result.stdout, '')

    def test_candidate_identity_must_match_and_directories_must_be_distinct(self):
        self.write_candidate(self.right, commit='c' * 40)
        self.assertIn('identify different sources', self.run_comparison().stderr)
        self.assertIn('two distinct candidate directories', self.run_comparison(self.left).stderr)

    def test_rejects_an_artifact_link_outside_the_candidate(self):
        (self.right / self.package).unlink()
        (self.right / self.package).symlink_to(self.left / self.package)
        result = self.run_comparison()
        self.assertEqual(result.returncode, 1)
        self.assertIn('Invalid candidate artifact', result.stderr)
