import json
import unittest

from drive_downloader.plans import DownloadItem, DownloadPlan, ExecutionSettings


def item(path='plates/frame.exr', **kwargs):
    return DownloadItem('stable-file-id', path.split('/')[-1], path, **kwargs)


def plan(items=(), **kwargs):
    return DownloadPlan('google-drive', 'stable-folder-id', 'folder', 'public', items, **kwargs)


class DownloadPlanTests(unittest.TestCase):
    def test_manifest_roundtrip_preserves_hierarchy_known_and_unknown(self):
        original = plan([item('plates', kind='folder'), item(),
                         item('empty.bin', size=0, hashes={'md5': 'D41D8CD98F00B204E9800998ECF8427E'})],
                        warnings=['Listing completeness is unknown'])
        manifest = json.loads(json.dumps(original.to_dict()))
        restored = DownloadPlan.from_dict(manifest)
        self.assertEqual(restored, original)
        self.assertIsNone(manifest['items'][1]['size'])
        self.assertIsNone(manifest['items'][1]['hashes'])
        self.assertEqual(manifest['items'][2]['size'], 0)
        self.assertEqual(restored.items[2].hashes['md5'], 'd41d8cd98f00b204e9800998ecf8427e')
        self.assertEqual(restored.warnings, ('Listing completeness is unknown',))

    def test_transfer_access_material_never_exported_or_printed(self):
        reference = {'url': 'https://example.test/file?secret=token', 'cookie': 'private'}
        original = plan([item(transfer_reference=reference)])
        serialized = json.dumps(original.to_dict())
        self.assertNotIn('secret', serialized)
        self.assertNotIn('private', repr(original))
        self.assertNotIn('transfer_reference', serialized)
        restored = DownloadPlan.from_dict(json.loads(serialized))
        self.assertIsNone(restored.items[0].transfer_reference)
        self.assertIs(original.items[0].transfer_reference, reference)

    def test_unsafe_paths_rejected(self):
        for path in ('/absolute', '../escape', 'a/../b', './file', 'a//b', 'a/',
                     'C:/file', r'a\b', '', 'a/\x00b', 'a/\nb'):
            with self.subTest(path=path), self.assertRaises(ValueError):
                item(path)

    def test_duplicate_paths_and_file_parent_collision_rejected(self):
        for paths in [('a.exr', 'A.EXR'), ('caf\u00e9.exr', 'cafe\u0301.exr'),
                      ('plates', 'plates/frame.exr'), ('plates/frame.exr', 'PLATES')]:
            with self.subTest(paths=paths), self.assertRaises(ValueError):
                plan([item(path) for path in paths])

    def test_invalid_size_hash_and_folder_metadata_rejected(self):
        for kwargs in ({'size': -1}, {'size': True}, {'size': 1.5},
                       {'hashes': {'md5': 'not-a-hash'}}, {'hashes': {'MD5': 'aa'}},
                       {'hashes': {'md5': 'aa'}},
                       {'kind': 'folder', 'size': 0}, {'kind': 'unknown'}):
            with self.subTest(kwargs=kwargs), self.assertRaises(ValueError):
                item(**kwargs)

    def test_schema_version_and_extra_manifest_fields_rejected(self):
        for version in (0, 4, '1', True):
            manifest = plan().to_dict()
            manifest['schema_version'] = version
            with self.subTest(version=version), self.assertRaises(ValueError):
                DownloadPlan.from_dict(manifest)
        manifest = plan().to_dict()
        del manifest['schema_version']
        with self.assertRaises(ValueError):
            DownloadPlan.from_dict(manifest)
        manifest = plan([item()]).to_dict()
        manifest['items'][0]['transfer_reference'] = 'secret'
        with self.assertRaises(ValueError):
            DownloadPlan.from_dict(manifest)

    def test_execution_and_digest_roundtrip_and_legacy_exports(self):
        original = plan([item(size=20, hashes={'sha256': 'aa' * 32, 'md5': 'bb' * 16},
                              access_mode='public-resource-key', transfer_mode='direct', resume_checkpoint_bytes=4)],
                        execution=ExecutionSettings(2, 6), inventory_revision=3, index_complete=False)
        data = original.to_dict()
        self.assertEqual(data['items'][0]['source_version'], 'sha256:' + 'aa' * 32)
        self.assertEqual(data['items'][0]['resume_policy'], 'validated-range')
        self.assertEqual(DownloadPlan.from_dict(data), original)
        for version in (1, 2):
            legacy = original.to_dict(schema_version=2)
            legacy['schema_version'] = version
            if version == 1:
                del legacy['items'][0]['selected']
            restored = DownloadPlan.from_dict(legacy)
            self.assertIsNone(restored.execution)
            self.assertIsNone(restored.index_complete)
            self.assertIsNone(restored.items[0].resume_checkpoint_bytes)
            self.assertEqual(restored.items[0].source_version, 'sha256:' + 'aa' * 32)
            self.assertTrue(restored.items[0].selected)

    def test_v3_rejects_inconsistent_version_conflict_policy_and_checkpoint(self):
        for values in ({'source_version': 'sha256:fake'}, {'resume_policy': 'verified-tracks'},
                       {'transfer_mode': 'dash-assembly', 'resume_checkpoint_bytes': 4},
                       {'resume_checkpoint_bytes': 20}, {'resume_checkpoint_bytes': True}):
            with self.subTest(values=values):
                data = plan([item(size=20, transfer_mode='direct')]).to_dict()
                data['items'][0].update(values)
                with self.assertRaises(ValueError):
                    DownloadPlan.from_dict(data)
        with self.assertRaises(ValueError):
            ExecutionSettings(1, 0, existing_files='replace')

    def test_metadata_is_copied_and_read_only(self):
        hashes = {'md5': 'aa' * 16}
        source_items = [item(hashes=hashes)]
        source_warnings = ['Unknown completeness']
        result = plan(source_items, warnings=source_warnings)
        hashes.clear()
        source_items.clear()
        source_warnings.clear()
        self.assertEqual(result.items[0].hashes['md5'], 'aa' * 16)
        self.assertEqual(result.warnings, ('Unknown completeness',))
        with self.assertRaises(TypeError):
            result.items[0].hashes['md5'] = 'bb'


if __name__ == '__main__':
    unittest.main()
