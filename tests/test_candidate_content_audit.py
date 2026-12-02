import io
from pathlib import Path
import runpy
import subprocess
import tarfile
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
import zipfile

from research.packaging.audit_git_history import scan_history

AUDIT = runpy.run_path(str(Path(__file__).resolve().parents[1] / 'research/packaging/audit_candidate_content.py'))
ContentAudit = AUDIT['ContentAudit']


class CandidateContentAuditTests(unittest.TestCase):
    def test_history_audit_includes_removed_paths_without_emitting_them(self):
        prefix = '/home/private-history-fixture/'
        with TemporaryDirectory() as directory:
            git = ['git', '-C', directory, '-c', 'user.name=Fixture',
                   '-c', 'user.email=fixture@example.test', '-c', 'commit.gpgsign=false',
                   '-c', 'core.hooksPath=/dev/null']
            subprocess.run([*git, 'init', '-q'], check=True)
            artifact = Path(directory) / 'previous.txt'
            artifact.write_bytes(b'x' * (AUDIT['BLOCK'] - 2) + prefix.encode())
            subprocess.run([*git, 'add', artifact.name], check=True)
            subprocess.run([*git, 'commit', '-qm', 'Fixture with private path'], check=True)
            subprocess.run([*git, 'rm', '-q', artifact.name], check=True)
            subprocess.run([*git, 'commit', '-qm', 'Remove fixture'], check=True)

            report = scan_history(Path(directory), 'HEAD', [prefix])
            self.assertEqual(report['objects_scanned_by_type']['commit'], 2)
            self.assertEqual(report['matching_objects_by_type_and_pattern'],
                             {'blob': {'configured_path_prefix': 1}})
            self.assertNotIn(prefix, str(report))

    def test_scans_nested_archives_and_binary_boundaries_without_emitting_matches(self):
        prefix = '/home/private-fixture/'
        zipped = io.BytesIO()
        with zipfile.ZipFile(zipped, 'w', compression=zipfile.ZIP_DEFLATED) as archive:
            archive.writestr('binary.bin', b'\0' * (AUDIT['BLOCK'] - 2) + prefix.encode())
        source = io.BytesIO()
        with tarfile.open(fileobj=source, mode='w') as archive:
            blob = zipped.getvalue()
            entry = tarfile.TarInfo('backend.whl')
            entry.size = len(blob)
            archive.addfile(entry, io.BytesIO(blob))
            link = tarfile.TarInfo('separate-link')
            link.type = tarfile.SYMTYPE
            link.linkname = prefix + 'elsewhere'
            archive.addfile(link)
        source.seek(0)
        audit = ContentAudit([prefix])
        audit.tar(source)
        summary = audit.report()
        self.assertEqual(summary['nested_archives'], 1)
        self.assertEqual(summary['matches_by_pattern']['configured_path_prefix'], 2)
        self.assertNotIn(prefix, str(summary))

    def test_marks_a_malformed_nested_archive_as_not_decoded(self):
        source = io.BytesIO()
        with tarfile.open(fileobj=source, mode='w') as archive:
            entry = tarfile.TarInfo('broken.whl')
            entry.size = 3
            archive.addfile(entry, io.BytesIO(b'bad'))
        source.seek(0)
        audit = ContentAudit(['/private/fixture/'])
        audit.tar(source)
        self.assertEqual(audit.report()['unreadable_nested_archives_by_suffix'], {'.whl': 1})

    def test_scan_frozen_count_carchive_and_raw_pyz_without_reporting_values(self):
        prefix = b'/private/fixture/'
        raw_script = b'bootstrap \x00' + prefix
        raw_module = b'compiled string \x00' + prefix

        def extract_pyz(name, *, raw):
            self.assertTrue(raw)
            return {'module': raw_module, 'namespace': None}[name]

        pyz = SimpleNamespace(toc={'module': (), 'namespace': ()}, extract=extract_pyz)

        def open_archive(name):
            self.assertEqual(name, 'PYZ.pyz')
            return pyz

        def extract_carchive(name):
            self.assertEqual(name, 'script')
            return raw_script

        carchive = SimpleNamespace(
            toc={'script': (0, 0, len(raw_script), 1, 's'), 'PYZ.pyz': (0, 0, 0, 0, 'z')},
            open_embedded_archive=open_archive, extract=extract_carchive,
        )
        result = AUDIT['scan_frozen_archive'](carchive, [prefix])
        self.assertEqual(result['decoded_members'], 2)
        self.assertEqual(result['namespace_entries'], 1)
        self.assertEqual(result['matches_by_pattern']['configured_path_prefix'], 2)
        self.assertNotIn(prefix.decode(), str(result))
