from contextlib import nullcontext
import json
from threading import Event
from time import monotonic
import unittest
from unittest.mock import Mock, patch

from requests.exceptions import Timeout

from drive_downloader.errors import AppError, error_payload
from drive_downloader.http_transport import HTTPPolicyError, validate_url
from drive_downloader.providers import ProviderRegistry
from drive_downloader.source_review import (ASSET_LIMIT, HTML_LIMIT, GalleryRenderUnavailable,
                                            inspect_source, page_assets, source_thumbnail)


def fixture(body=b'', *, mime='text/html', url='https://example.test/gallery/'):
    response = Mock(status_code=200, headers={'Content-Type': mime}, url=url)
    response.iter_content.side_effect = lambda _, limit: [body[:limit]]
    client = Mock(validate_url=validate_url)
    client.open.side_effect = lambda _, **options: nullcontext(response)
    return client, response


class SourceReviewTests(unittest.TestCase):
    def test_html_collects_images_gifs_video_audio_and_downloadable_links(self):
        body = b'''<title> Summer gallery </title><base href="/media/">
            <img src="photo.jpg" srcset="photo@2x.jpg 2x, photo.jpg 1x">
            <img data-src="/animation.gif"><img src="data:image/png;base64,QQ==">
            <picture><source srcset="cover.webp 1x"><img src="cover.jpg"></picture>
            <video poster="https://cdn.example.test/poster.jpg"><source src="trailer.mp4"></video>
            <audio src="theme.mp3"></audio><a href="guide.pdf#page=3">Guide</a>
            <iframe title="Embedded video" src="https://www.youtube.com/embed/dQw4w9WgXcQ"></iframe>
            <a href="/other">Other page</a><a href="javascript:alert(1)">Ignore</a>'''
        client, response = fixture(body)
        result = inspect_source(ProviderRegistry(http_client=client), response.url)
        self.assertEqual(result['kind'], 'gallery')
        self.assertEqual(result['title'], 'Summer gallery')
        self.assertFalse(result['truncated'])
        self.assertEqual({item['name']: item['kind'] for item in result['items']}, {
            'photo.jpg': 'image', 'photo@2x.jpg': 'image', 'animation.gif': 'image',
            'cover.webp': 'image', 'cover.jpg': 'image', 'poster.jpg': 'image',
            'trailer.mp4': 'video', 'theme.mp3': 'audio', 'guide.pdf': 'file', 'Embedded video': 'embed',
        })
        self.assertEqual(result['items'][0]['url'], 'https://example.test/media/photo.jpg')
        response.iter_content.assert_called_once_with(65536, limit=HTML_LIMIT + 1)

    def test_dedicated_sources_stay_in_their_own_review_and_youtube_uses_media(self):
        client, _ = fixture()
        registry = ProviderRegistry(http_client=client)
        self.assertEqual(inspect_source(registry, 'https://youtu.be/dQw4w9WgXcQ'), {'kind': 'media'})
        self.assertEqual(inspect_source(registry, 'https://github.com/example/project/releases/latest'),
                         {'kind': 'source', 'provider': 'github-release', 'item_type': 'folder'})
        client.open.assert_not_called()

    def test_direct_files_are_reviewed_without_reading_the_body(self):
        client, response = fixture(mime='application/octet-stream', url='https://example.test/download.zip')
        result = inspect_source(ProviderRegistry(http_client=client), response.url)
        self.assertEqual(result, {'kind': 'source', 'provider': 'http', 'item_type': 'file', 'name': 'download.zip'})
        response.iter_content.assert_not_called()

    def test_inline_video_offers_media_review_and_preserves_original_file_fallback(self):
        client, response = fixture(mime='video/mp4', url='https://example.test/clip.mp4')
        registry = ProviderRegistry(http_client=client)
        self.assertEqual(inspect_source(registry, response.url),
                         {'kind': 'media', 'allow_original_file': True})
        response.headers['Content-Disposition'] = 'attachment'
        self.assertEqual(inspect_source(registry, response.url)['kind'], 'source')
        response.iter_content.assert_not_called()

    def test_origin_refusals_and_network_errors_stop_review(self):
        client, response = fixture(b'<html>Denied</html>')
        registry = ProviderRegistry(http_client=client)
        for status in (403, 404, 429, 503):
            with self.subTest(status=status):
                response.status_code = status
                with self.assertRaises(AppError) as caught:
                    inspect_source(registry, response.url)
                self.assertEqual(caught.exception.code, 'source_review_http')
                self.assertIn(f'HTTP {status}', error_payload(caught.exception)['error_translations']['en'])
        response.iter_content.assert_not_called()
        client.open.side_effect = Timeout('transport detail with private URL')
        with self.assertRaises(AppError) as caught:
            inspect_source(registry, response.url)
        self.assertEqual(caught.exception.code, 'source_review_network')
        self.assertNotIn('private URL', str(caught.exception))

    def test_html_without_a_gallery_can_use_media_analysis_or_save_html(self):
        client, response = fixture(b'<html><title>Plain page</title></html>')
        self.assertEqual(inspect_source(ProviderRegistry(http_client=client), response.url),
                         {'kind': 'media', 'allow_html_file': True})

    def test_browser_discoveries_are_added_to_existing_gallery_for_the_final_page(self):
        client, response = fixture(b'<title>Gallery</title><img src="/cover.jpg">',
                                   url='https://example.test/new/location/')
        renderer = Mock(return_value=([
            ('https://example.test/cover.jpg#duplicate', 'image'),
            ('https://example.test/download?image=two', 'image'),
            ('https://example.test/video.mp4?signature=a,b', 'video'),
            ('https://example.test/report%2EPDF#summary', 'link'),
            ('https://example.test/export?id=7', 'file'),
            ('https://example.test/sound.ogg', 'file'),
            ('https://example.test/about', 'link'),
            ('https://example.test/live.m3u8', 'video'),
            ('file:///home/example/private.png', 'image'),
            ('https://example.test/wrong', []),
        ], False))
        result = inspect_source(ProviderRegistry(http_client=client), 'https://example.test/old', renderer=renderer)
        self.assertEqual(result['kind'], 'gallery')
        self.assertFalse(result['truncated'])
        self.assertEqual(result['title'], 'Gallery')
        self.assertEqual([(item['name'], item['kind']) for item in result['items']], [
            ('cover.jpg', 'image'), ('download', 'image'), ('video.mp4', 'video'),
            ('report.PDF', 'file'), ('export', 'file'), ('sound.ogg', 'audio'),
        ])
        self.assertEqual(renderer.call_args.args, (response.url,))
        self.assertGreater(renderer.call_args.kwargs['deadline'], monotonic())
        client.open.assert_called_once()

    def test_optional_renderer_cannot_remove_static_results_or_change_direct_files(self):
        registry_client, response = fixture(b'<img src="/cover.jpg">')
        registry = ProviderRegistry(http_client=registry_client)
        renderer = Mock(side_effect=GalleryRenderUnavailable)
        result = inspect_source(registry, response.url, renderer=renderer)
        self.assertTrue(result['truncated'])
        self.assertEqual([item['name'] for item in result['items']], ['cover.jpg'])
        response.headers = {'Content-Type': 'application/zip'}
        renderer.reset_mock()
        self.assertEqual(inspect_source(registry, response.url, renderer=renderer)['kind'], 'source')
        self.assertEqual(inspect_source(registry, 'https://youtu.be/dQw4w9WgXcQ', renderer=renderer)['kind'], 'media')
        renderer.assert_not_called()

    def test_invalid_base_keeps_relative_assets_bound_to_the_response_url(self):
        client, response = fixture()
        _, items, _ = page_assets(b'<base href="https://[malformed"><img src="file.png">', response.url, client)
        self.assertEqual(items[0]['url'], 'https://example.test/gallery/file.png')

    def test_review_finds_assets_in_lazy_sources_preloads_and_embedded_files(self):
        body = b'''<link rel="preload" as="image" href="/hero">
            <img data-lazy-srcset="/small.webp 1x, /large.webp 2x" data-original-src="/full.png">
            <svg><image href="/art.svg"></image></svg>
            <object data="/guide.pdf" type="application/pdf"></object>
            <a href="/animation.mng">MNG animation</a>
            <embed src="/sample" type="audio/mpeg">
            <video src="/movie.mp4"><track src="/subtitles"></video>
            <iframe src="https://other.test/page"></iframe>'''
        client, response = fixture()
        _, items, _ = page_assets(body, response.url, client)
        self.assertEqual({item['name']: item['kind'] for item in items}, {
            'hero': 'image', 'small.webp': 'image', 'large.webp': 'image', 'full.png': 'image',
            'art.svg': 'image', 'guide.pdf': 'file', 'sample': 'audio', 'movie.mp4': 'video',
            'subtitles': 'file', 'animation.mng': 'image',
        })

    def test_thumbnail_mime_and_transport_policy_are_enforced(self):
        client, response = fixture(b'GIF89a', mime='image/gif')
        self.assertEqual(source_thumbnail(client, response.url), 'data:image/gif;base64,R0lGODlh')
        response.headers = {'Content-Type': 'image/svg+xml'}
        self.assertIsNone(source_thumbnail(client, response.url))
        client.open.side_effect = HTTPPolicyError('Blocked destination')
        self.assertIsNone(source_thumbnail(client, response.url))

    def test_responsive_sources_keep_url_commas_and_skip_inline_data(self):
        body = b'''<link rel="preload" as="image"
                imagesrcset="/responsive,large.webp?sig=a,b 800w, /responsive-small.webp 400w">
            <img srcset="data:image/png;base64,AAAA 1x, /photo.png?sig=c,d 2x">
            <picture><source srcset="/art,alt.png, /fallback.gif"></picture>
            <img data-lazy-srcset="/lazy.webp custom(/decoy.png, /another.png), /fallback.gif 2x">'''
        client, response = fixture(body)
        result = inspect_source(ProviderRegistry(http_client=client), response.url)
        self.assertEqual([item['url'] for item in result['items']], [
            'https://example.test/responsive,large.webp?sig=a,b',
            'https://example.test/responsive-small.webp',
            'https://example.test/photo.png?sig=c,d',
            'https://example.test/art,alt.png',
            'https://example.test/fallback.gif',
            'https://example.test/lazy.webp',
        ])

    def test_inline_styles_add_image_urls_to_the_same_gallery(self):
        body = br'''<base href="/assets/">
            <style>
                /* url(comment.png) */
                .cover { background: URL("cover\20 art.jpg"); }
                .icon { mask: url(icons/mask\).svg#shape); }
                .label::after { content: "url(decoy.png)"; }
                @import url(external.css);
                @font-face /* old SVG font */ { src: url(font.woff2), url('font.svg#legacy'); }
                .vector { background-image: url(illustration.svg#frame); }
            </style>
            <div style="background-image: url(motion.gif), url(cover%20art.jpg), url(#shape)"></div>
            <img src="motion.gif">
            <div style="background: url(data:image/png;base64,AAAA)"></div>'''
        client, response = fixture(body)
        result = inspect_source(ProviderRegistry(http_client=client), response.url)
        self.assertEqual([(item['url'], item['kind']) for item in result['items']], [
            ('https://example.test/assets/motion.gif', 'image'),
            ('https://example.test/assets/cover%20art.jpg', 'image'),
            ('https://example.test/assets/icons/mask).svg', 'image'),
            ('https://example.test/assets/illustration.svg', 'image'),
        ])
        client.open.assert_called_once_with(response.url)

    def test_linked_stylesheet_images_use_the_final_stylesheet_url(self):
        body = b'''<base href="/layout/">
            <link href="theme.css" rel="StyleSheet"><link rel="stylesheet" href="theme.css#top">
            <link rel="icon" href="/not-a-stylesheet.css">
            <img src="/cover.png">'''
        client, response = fixture(body)
        css_url = 'https://example.test/layout/theme.css'
        _, css = fixture(b'.cover {background: url(../photo.gif?signature=a,b), url(https://example.test/cover.png)}',
                         mime='text/css; charset=utf-8', url='https://cdn.example.test/assets/styles/theme.css')
        responses = {response.url: response, css_url: css}
        client.open.side_effect = lambda url: nullcontext(responses[url])
        result = inspect_source(ProviderRegistry(http_client=client), response.url)
        self.assertEqual([item['url'] for item in result['items']], [
            'https://example.test/cover.png', 'https://cdn.example.test/assets/photo.gif?signature=a,b',
        ])
        self.assertFalse(result['truncated'])
        self.assertEqual([call.args[0] for call in client.open.call_args_list], [response.url, css_url])

    def test_stylesheet_imports_follow_a_redirect_and_skip_cycles(self):
        body = b'''<base href="/layout/">
            <style>@layer page, images; @import "inline.css" layer(images);
                   .label { content: "@import 'decoy.css';"; }</style>
            <style type="text/x-template">@import "ignored.css";</style>
            <div style="@import 'also-ignored.css';"></div>
            <link href="theme.css" rel="stylesheet"><img src="/cover.png">'''
        client, response = fixture(body)
        linked = 'https://example.test/layout/theme.css'
        inline = 'https://example.test/layout/inline.css'
        final = 'https://cdn.example.test/assets/main.css'
        child = 'https://cdn.example.test/assets/css/child.css?version=1'
        grandchild = 'https://cdn.example.test/nested/final.css'
        responses = {response.url: response}

        def stylesheet(request, body, *, final_url=None):
            _, css = fixture(body, mime='text/css', url=final_url or request)
            responses[request] = css

        stylesheet(inline, b'@import url("theme.css"); .image {background: url("inline.png");}')
        stylesheet(linked, br'''/* @import "ignored.css"; */
            @charset "UTF-8";
            @import/* child sheet */ url("css/child.css?version=1") layer(images)
                supports(display: grid) screen;
            @import url("css/child.css?version=1#again");
            .cover { background: url(theme.png); }
            @import url("ignored.css");''', final_url=final)
        stylesheet(child, b'''@import "../main.css";
            @import "https://example.test/layout/theme.css";
            @import "../../nested/final.css";
            .cover { background: url("../photo.webp"); }''')
        stylesheet(grandchild, b'.hero { background: url(gallery.gif); }')
        client.open.side_effect = lambda url: nullcontext(responses[url])

        result = inspect_source(ProviderRegistry(http_client=client), response.url)
        self.assertEqual({item['url'] for item in result['items']}, {
            'https://example.test/cover.png', 'https://example.test/layout/inline.png',
            'https://cdn.example.test/assets/theme.png', 'https://cdn.example.test/assets/photo.webp',
            'https://cdn.example.test/nested/gallery.gif',
        })
        self.assertFalse(result['truncated'])
        self.assertCountEqual([call.args[0] for call in client.open.call_args_list], responses)

    def test_fast_stylesheet_imports_are_read_while_another_sheet_waits(self):
        body = b'<link rel="stylesheet" href="/slow.css"><link rel="stylesheet" href="/fast.css">'
        client, response = fixture(body)
        _, fast = fixture(b'@import url(/nested.css);', mime='text/css', url='https://example.test/fast.css')
        _, nested = fixture(b'@import "/outside-budget.css"; .x { background: url(photo.png); }',
                            mime='text/css', url='https://example.test/nested.css')
        release, finished = Event(), Event()

        def open_url(url):
            if url.endswith('/slow.css'):
                try:
                    release.wait(3)
                    raise Timeout()
                finally:
                    finished.set()
            return nullcontext({response.url: response, fast.url: fast, nested.url: nested}[url])

        client.open.side_effect = open_url
        try:
            with patch.multiple('drive_downloader.page_styles', STYLESHEET_LIMIT=3, STYLESHEET_SECONDS=0.35):
                result = inspect_source(ProviderRegistry(http_client=client), response.url)
            self.assertFalse(finished.is_set())
        finally:
            release.set()
            self.assertTrue(finished.wait(3))
        self.assertTrue(result['truncated'])
        self.assertEqual([item['name'] for item in result['items']], ['photo.png'])
        self.assertNotIn('https://example.test/outside-budget.css', [call.args[0] for call in client.open.call_args_list])

    def test_stylesheet_limits_preserve_the_html_and_completed_css_images(self):
        body = b'''<img src="/html.png">
            <link rel="stylesheet" href="/slow.css">
            <link rel="stylesheet" href="/fast.css"><link rel="stylesheet" href="/excess.css">'''
        client, response = fixture(body)
        _, fast = fixture(b'.cover {background:url(/css.gif)} /* ' + b'-' * 250,
                          mime='text/css', url='https://example.test/fast.css')
        release = Event()
        finished = Event()

        def open_url(url):
            if url.endswith('/slow.css'):
                try:
                    release.wait(3)
                    raise Timeout()
                finally:
                    finished.set()
            return nullcontext({response.url: response, fast.url: fast}[url])

        client.open.side_effect = open_url
        try:
            with patch.multiple('drive_downloader.page_styles', STYLESHEET_LIMIT=2,
                                STYLESHEET_BYTES=64, STYLESHEET_SECONDS=0.3):
                result = inspect_source(ProviderRegistry(http_client=client), response.url)
            self.assertFalse(finished.is_set())
        finally:
            release.set()
            self.assertTrue(finished.wait(3))
        self.assertTrue(result['truncated'])
        self.assertEqual([item['name'] for item in result['items']], ['html.png', 'css.gif'])
        fast.iter_content.assert_called_once_with(16384, limit=65)
        self.assertNotIn('https://example.test/excess.css', [call.args[0] for call in client.open.call_args_list])

    def test_stylesheet_http_policy_failures_leave_the_page_assets_available(self):
        client, response = fixture(b'<link rel="stylesheet" href="/blocked.css"><img src="/preview.jpg">')
        client.open.side_effect = [nullcontext(response), HTTPPolicyError('Blocked destination')]
        result = inspect_source(ProviderRegistry(http_client=client), response.url)
        self.assertTrue(result['truncated'])
        self.assertEqual([item['name'] for item in result['items']], ['preview.jpg'])

    def test_review_discovers_serialized_media_and_deduplicates_existing_tags(self):
        body = b'''<title>Metadata gallery</title>
          <meta property="og:video" content="https://www.youtube.com/embed/dQw4w9WgXcQ">
          <script type="application/ld+json">{"@graph": [
            {"@type": ["MediaObject", "https://schema.org/ImageObject"], "contentUrl": {"@id": "/asset/hero"}},
            {"@type": "VideoObject", "contentUrl": "/film.mp4", "thumbnailUrl": ["/poster.jpg"],
             "embedUrl": "https://www.youtube.com/embed/dQw4w9WgXcQ"},
            {"@type": "WebPage", "url": "/not-a-file"}
          ]}</script>
          <div itemscope itemtype="https://schema.org/AudioObject">
            <meta itemprop="contentUrl" content="/asset/audio">
          </div>
          <script type="application/json" id="page-state">{
             "gallery": [{"imageUrl": "/motion.gif"}, {"src": "/poster.jpg"}],
             "downloadUrl": "/guide.pdf?signature=a%2Bb%3D", "description": "https://example.test/decoy.jpg"
          }</script>
          <script type="application/json">{"imageUrl":"/malformed.png"</script>
          <script>window.state = {"imageUrl":"/executable.png"}</script>
          <img src="/motion.gif">'''
        client, response = fixture(body)
        result = inspect_source(ProviderRegistry(http_client=client), response.url)
        self.assertEqual(result['kind'], 'gallery')
        self.assertEqual({item['url']: item['kind'] for item in result['items']}, {
            'https://www.youtube.com/embed/dQw4w9WgXcQ': 'embed',
            'https://example.test/asset/hero': 'image',
            'https://example.test/film.mp4': 'video',
            'https://example.test/poster.jpg': 'image',
            'https://example.test/asset/audio': 'audio',
            'https://example.test/motion.gif': 'image',
            'https://example.test/guide.pdf?signature=a%2Bb%3D': 'file',
        })
        self.assertEqual(len(result['items']), 7)
        client.open.assert_called_once_with(response.url)

    def test_structured_assets_share_the_analysis_limit(self):
        client, response = fixture()
        state = json.dumps([{'imageUrl': f'/image-{index}.jpg'} for index in range(ASSET_LIMIT + 1)])
        body = f'<script type="application/json">{state}</script>'.encode()
        _, items, truncated = page_assets(body, response.url, client)
        self.assertEqual(len(items), ASSET_LIMIT)
        self.assertTrue(truncated)
