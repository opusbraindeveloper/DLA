import copy
import unittest

from drive_downloader.media_catalog import (
    MediaCatalogError,
    MediaFormat,
    MediaItem,
    MediaSelection,
)


def fmt(fid, *, video="none", audio="none", protocol="https", **kwargs):
    return MediaFormat(fid, "mp4", protocol, video_codec=video,
                       audio_codec=audio, **kwargs)


def item(formats, *, extractor="Demo", media_id="item-1"):
    return MediaItem(extractor, media_id, "Example title", tuple(formats))


class MediaCatalogTests(unittest.TestCase):
    def test_extractor_projection_exports_only_allowlisted_metadata(self):
        raw = {
            "extractor_key": "Demo", "id": "item-1", "title": "Example title",
            "formats": [{"format_id": "v1", "ext": "mp4", "protocol": "https",
                         "vcodec": "h264", "acodec": "none", "width": 1920,
                         "filesize": 123, "filesize_approx": 124,
                         "url": "https://private.invalid/file?token=secret#frag",
                         "http_headers": {"Authorization": "secret"},
                         "cookies": [{"name": "session", "value": "secret"}],
                         "fragments": [{"url": "https://private.invalid/part"}],
                         "extra_backend_field": "secret"}],
            "webpage_url": "https://private.invalid/page", "_some_future_field": "secret",
        }
        exported = MediaItem.from_extractor(raw).to_dict()
        serialized = repr(exported)
        for secret in ("private.invalid", "Authorization", "session", "fragments",
                       "extra_backend_field", "some_future_field", "secret"):
            self.assertNotIn(secret, serialized)
        self.assertEqual(set(exported), {"schema_version", "extractor", "media_id", "title", "formats"})
        self.assertEqual(set(exported["formats"][0]), set(MediaFormat.__dataclass_fields__))


    def test_exact_and_estimated_sizes_remain_distinct_and_optional(self):
        f = MediaFormat("f", "mp4", "https", size=100, estimated_size=101)
        self.assertEqual(f.to_dict()["size"], 100)
        self.assertEqual(f.to_dict()["estimated_size"], 101)
        self.assertIsNone(MediaFormat("g", "mp4", "https").size)
        self.assertIsNone(MediaFormat("g", "mp4", "https").estimated_size)


    def test_unknown_codecs_are_unknown_not_absent_tracks(self):
        f = MediaFormat("f", "mp4", "https", video_codec="future-video",
                        audio_codec="future-audio")
        self.assertIs(f.has_video, True)
        self.assertIs(f.has_audio, True)
        unknown = MediaFormat("g", "mp4", "https")
        self.assertIsNone(unknown.has_video)
        self.assertIsNone(unknown.has_audio)


    def test_invalid_numeric_values_raise_catalog_error(self):
        for value in [True, float("nan"), float("inf"), -float("inf"), -1, 2**53, 10**10000]:
            with self.subTest(value_type=type(value).__name__):
                with self.assertRaises(MediaCatalogError):
                    MediaFormat("f", "mp4", "https", size=value)


    def test_identifier_protocol_and_numeric_bounds_are_enforced(self):
            cases = [
                ("format_id", "bad/id"), ("format_id", "x" * 129),
                ("protocol", "https://evil"), ("extension", "mp4?x"),
                ("width", -1), ("height", 2**53), ("fps", -0.1),
                ("fps", float("nan")), ("size", 1.5), ("estimated_size", True),
            ]
            for field, value in cases:
                with self.subTest(field=field, value=value):
                    args = dict(format_id="f", extension="mp4", protocol="https")
                    args[field] = value
                    with self.assertRaises(MediaCatalogError):
                        MediaFormat(**args)


    def test_duplicate_format_ids_rejected(self):
        with self.assertRaisesRegex(MediaCatalogError, "media_formats_invalid"):
            item([fmt("same"), fmt("same")])


    def test_catalog_roundtrip_is_strict_about_version_and_unknown_fields(self):
        original = item([fmt("f", video="h264", audio="aac")])
        data = original.to_dict()
        self.assertEqual(MediaItem.from_dict(copy.deepcopy(data)), original)
        for mutate in (
            lambda d: d.update(schema_version=True),
            lambda d: d.update(schema_version=2),
            lambda d: d.update(unexpected="value"),
            lambda d: d["formats"][0].update(unexpected="value"),
        ):
            changed = copy.deepcopy(data)
            mutate(changed)
            with self.assertRaises(MediaCatalogError):
                MediaItem.from_dict(changed)


    def test_selection_roundtrip_and_source_or_format_changes_fail_closed(self):
        source = item([fmt("a", video="h264", audio="aac")])
        selection = MediaSelection("Demo", "item-1", "original", ("a",))
        self.assertEqual(MediaSelection.from_dict(selection.to_dict()), selection)
        with self.assertRaisesRegex(MediaCatalogError, "media_selection_source_changed"):
            selection.resolve(item(source.formats, extractor="Other"))
        with self.assertRaisesRegex(MediaCatalogError, "media_selection_source_changed"):
            selection.resolve(item(source.formats, media_id="other"))
        with self.assertRaisesRegex(MediaCatalogError, "media_selection_format_unavailable"):
            selection.resolve(item([fmt("renamed", video="h264", audio="aac")]))
        broken = selection.to_dict()
        broken["future"] = True
        with self.assertRaises(MediaCatalogError):
            MediaSelection.from_dict(broken)


    def test_original_audio_video_and_combined_tracks_resolve(self):
        source = item([fmt("mux", video="h264", audio="aac"),
                       fmt("aud", audio="aac"), fmt("vid", video="h264")])
        self.assertEqual(MediaSelection("Demo", "item-1", "original", ("mux",)).resolve(source), (source.formats[0],))
        self.assertEqual(MediaSelection("Demo", "item-1", "audio", ("aud",)).resolve(source), (source.formats[1],))
        self.assertEqual(MediaSelection("Demo", "item-1", "video", ("vid",)).resolve(source), (source.formats[2],))
        both = MediaSelection("Demo", "item-1", "combined", ("vid", "aud"))
        self.assertEqual(both.resolve(source), (source.formats[2], source.formats[1]))
        reverse = MediaSelection("Demo", "item-1", "combined", ("aud", "vid"))
        self.assertEqual(reverse.resolve(source), (source.formats[1], source.formats[2]))
        self.assertEqual(MediaSelection("Demo", "item-1", "combined", ("mux",)).resolve(source), (source.formats[0],))


    def test_incompatible_track_selections_are_rejected(self):
        selections = [
            MediaSelection("Demo", "item-1", "audio", ("mux",)),
            MediaSelection("Demo", "item-1", "video", ("mux",)),
            MediaSelection("Demo", "item-1", "combined", ("aud",)),
        ]
        source = item([fmt("mux", video="h264", audio="aac"), fmt("aud", audio="aac")])
        for selection in selections:
            with self.subTest(selection=selection):
                with self.assertRaisesRegex(MediaCatalogError, "media_selection_tracks_incompatible"):
                    selection.resolve(source)


    def test_drm_and_unsupported_protocol_are_rejected(self):
        bad_formats = [
            fmt("drm", video="h264", audio="aac", drm=True),
            fmt("unknown", video="h264", audio="aac", protocol="ftp"),
        ]
        for bad in bad_formats:
            selection = MediaSelection("Demo", "item-1", "original", (bad.format_id,))
            with self.assertRaises(MediaCatalogError):
                selection.resolve(item([bad]))


if __name__ == "__main__":
    unittest.main()
