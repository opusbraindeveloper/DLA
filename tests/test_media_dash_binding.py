import unittest
import xml.etree.ElementTree as ET

from drive_downloader.media_catalog import MediaCatalogError, MediaFormat
from drive_downloader.media_dash_binding import (
    DASHCapture, DASHOrigin, FIELD, NS, classify_dash_rows, install_dash_capture,
)


class DASHBindingTests(unittest.TestCase):
    def tree(self):
        return ET.fromstring(f'''<MPD xmlns="{NS[1:-1]}">
          <Period id="one"><AdaptationSet id="a"><Representation id="repeated"/>
            <Representation id="different"/></AdaptationSet></Period>
          <Period id="two"><AdaptationSet id="b"><Representation id="repeated"/>
          </AdaptationSet></Period></MPD>''')

    def observe(self, capture, root, row, pi, ri=0):
        adaptation = root.findall(NS + 'Period')[pi].find(NS + 'AdaptationSet')
        rep = adaptation.findall(NS + 'Representation')[ri]
        capture.remember_response('https://media.example/a.mpd?SECRET',
                                  'https://media.example/a.mpd?SECRET', ET.tostring(root))
        capture.observe_row(row, root, 'https://media.example/a.mpd?SECRET', pi, adaptation, rep)

    def test_exact_node_origin_and_ordered_period_merge(self):
        capture, root = DASHCapture(), self.tree()
        first, second = {'format_id': 'backend'}, {'format_id': 'backend'}
        self.observe(capture, root, first, 0)
        self.observe(capture, root, second, 1)
        self.assertNotIn(FIELD, first)
        self.assertEqual(capture.merge_key(('same',), first), capture.merge_key(('same',), second))
        capture.observe_merge(first, first)
        capture.observe_merge(first, second)
        capture.attach([first])
        origins = first[FIELD]
        self.assertEqual([o.key for o in origins], [(0, 0, 0), (1, 0, 0)])
        self.assertEqual([o.period_id for o in origins], ['one', 'two'])
        self.assertEqual([o.representation_id for o in origins], ['repeated', 'repeated'])
        self.assertEqual(origins[0].tree_sha256, origins[1].tree_sha256)
        self.assertNotIn('SECRET', repr(origins))

    def test_distinct_static_representations_keep_equal_backend_rows_separate(self):
        capture, root = DASHCapture(), self.tree()
        root.remove(root[1])
        first, second = {'format_id': 'first'}, {'format_id': 'second'}
        self.observe(capture, root, first, 0)
        self.observe(capture, root, second, 0, 1)
        self.assertNotEqual(capture.merge_key(('same',), first), capture.merge_key(('same',), second))
        capture.observe_merge(first, first)
        capture.observe_merge(second, second)
        capture.attach([first, second])
        self.assertEqual(first[FIELD][0].key, (0, 0, 0))
        self.assertEqual(second[FIELD][0].key, (0, 0, 1))

    def test_same_period_collapse_is_rejected(self):
        capture, root = DASHCapture(), self.tree()
        first, second = {}, {}
        self.observe(capture, root, first, 0)
        self.observe(capture, root, second, 0, 1)
        capture.observe_merge(first, first)
        with self.assertRaisesRegex(MediaCatalogError, 'binding_ambiguous'):
            capture.observe_merge(first, second)

    def test_wrong_node_or_period_is_rejected(self):
        capture, root = DASHCapture(), self.tree()
        adaptation = root[0][0]
        capture.remember_response('https://media.example/a.mpd', 'https://media.example/a.mpd', ET.tostring(root))
        with self.assertRaisesRegex(MediaCatalogError, 'backend_mismatch'):
            capture.observe_row({}, root, 'https://media.example/a.mpd', 1, adaptation, adaptation[0])

    def test_different_trees_cannot_be_merged(self):
        capture, root = DASHCapture(), self.tree()
        first, second = {}, {}
        self.observe(capture, root, first, 0)
        changed = self.tree()
        changed[1].set('duration', 'PT5S')
        self.observe(capture, changed, second, 1)
        capture.observe_merge(first, first)
        with self.assertRaisesRegex(MediaCatalogError, 'binding_ambiguous'):
            capture.observe_merge(first, second)

    def test_classification_does_not_export_provenance_or_enable_direct(self):
        origin = DASHOrigin('https://media.example/a.mpd?SECRET', (0, 0, 0), None, None, 'a', '0' * 64)
        row = {'format_id': 'a', 'ext': 'mp4', 'protocol': 'https', 'vcodec': 'avc1', 'acodec': 'none', FIELD: (origin,)}
        direct = {'format_id': 'direct', 'protocol': 'https'}
        classify_dash_rows({'formats': [row, direct]})
        public = MediaFormat.from_extractor(row)
        self.assertEqual(public.delivery, 'dash')
        self.assertEqual(direct['protocol'], 'https')
        self.assertNotIn(FIELD, public.to_dict())
        self.assertNotIn('SECRET', repr(public))
        self.assertNotIn('tree_sha256', public.to_dict())

    def test_missing_provenance_and_changed_backend_fail_closed(self):
        capture = DASHCapture()
        with self.assertRaises(MediaCatalogError):
            capture.observe_merge({}, {})
        with self.assertRaises(MediaCatalogError):
            capture.attach([{}])
        with self.assertRaises(MediaCatalogError):
            install_dash_capture(object, 'class Other: pass')
        with self.assertRaises(MediaCatalogError):
            classify_dash_rows({'formats': [{FIELD: ('not an origin',)}]})

    def test_redirect_origin_uses_observed_final_url(self):
        capture, root = DASHCapture(), self.tree()
        original, final = 'https://media.example/old.mpd', 'https://cdn.example/new/main.mpd'
        capture.remember_response(original, final, ET.tostring(root))
        row, adaptation = {}, root[0][0]
        capture.observe_row(row, root, original, 0, adaptation, adaptation[0])
        capture.observe_merge(row, row)
        capture.attach([row])
        self.assertEqual(row[FIELD][0].manifest_url, final)

    def test_changed_final_response_invalidates_original_alias(self):
        original, final = 'https://media.example/old.mpd', 'https://cdn.example/new/main.mpd'
        for body, status in ((b'<html/>', 200), (ET.tostring(self.tree()), 503)):
            capture, root = DASHCapture(), self.tree()
            capture.remember_response(original, final, ET.tostring(root))
            capture.remember_response(final, final, body, status)
            with self.subTest(status=status), self.assertRaisesRegex(MediaCatalogError, 'binding_unavailable'):
                capture.observe_row({}, root, original, 0, root[0][0], root[0][0][0])

    def test_unobserved_or_transformed_xml_has_no_binding_authority(self):
        capture, root = DASHCapture(), self.tree()
        url = 'https://media.example/main.mpd'
        with self.assertRaisesRegex(MediaCatalogError, 'binding_unavailable'):
            capture.observe_row({}, root, url, 0, root[0][0], root[0][0][0])
        capture.remember_response(url, url, ET.tostring(root))
        root[0].set('id', 'changed')
        with self.assertRaisesRegex(MediaCatalogError, 'binding_unavailable'):
            capture.observe_row({}, root, url, 0, root[0][0], root[0][0][0])


if __name__ == '__main__':
    unittest.main()
