from decimal import Decimal
import unittest
from unittest.mock import patch

from drive_downloader.media_hls import HLSPlanError, parse_media_playlist

BASE='https://media.example/path/list.m3u8?PRIVATE'


def playlist(content, target=4):
    return ('#EXTM3U\n#EXT-X-TARGETDURATION:'+str(target)+'\n'+content+'\n#EXT-X-ENDLIST\n').encode()


class HLSPlanTests(unittest.TestCase):
    def test_vod_sequence_duration_and_secret_free_representation(self):
        plan=parse_media_playlist(playlist('#EXT-X-MEDIA-SEQUENCE:8\n#EXTINF:3.5,Title\npart.ts?SECRET'),BASE)
        self.assertEqual(plan.segments[0].sequence,8)
        self.assertEqual(plan.segments[0].duration,Decimal('3.5'))
        self.assertEqual(plan.segments[0].resource.url,'https://media.example/path/part.ts?SECRET')
        self.assertNotIn('SECRET',repr(plan))
        self.assertNotIn('PRIVATE',repr(plan))

    def test_byte_ranges_and_fmp4_initialization(self):
        plan=parse_media_playlist(playlist('#EXT-X-MAP:URI="file.mp4",BYTERANGE="20@0"\n#EXTINF:4,\n#EXT-X-BYTERANGE:10@20\nfile.mp4\n#EXTINF:2,\n#EXT-X-BYTERANGE:12\nfile.mp4'),BASE)
        first,second=plan.segments
        self.assertEqual((first.resource.offset,first.resource.length),(20,10))
        self.assertEqual((second.resource.offset,second.resource.length),(30,12))
        self.assertEqual(first.initialization.length,20)

    def test_discontinuities_and_map_changes_are_preserved(self):
        plan=parse_media_playlist(playlist('#EXT-X-DISCONTINUITY-SEQUENCE:2\n#EXT-X-MAP:URI="one.mp4"\n#EXTINF:4,\n1.m4s\n#EXT-X-DISCONTINUITY\n#EXT-X-MAP:URI="two.mp4"\n#EXTINF:4,\n2.m4s'),BASE)
        self.assertEqual([s.discontinuity for s in plan.segments],[2,3])
        self.assertNotEqual(plan.segments[0].initialization,plan.segments[1].initialization)

    def test_range_requires_same_previous_resource(self):
        for prefix in ('','#EXTINF:4,\na.ts\n','#EXTINF:4,\n#EXT-X-BYTERANGE:10@0\na.ts\n'):
            with self.subTest(prefix=prefix),self.assertRaises(HLSPlanError):
                parse_media_playlist(playlist(prefix+'#EXTINF:4,\n#EXT-X-BYTERANGE:5\nb.ts'),BASE)

    def test_rejects_live_and_master_without_implicit_selection(self):
        cases=[b'#EXTM3U\n#EXT-X-TARGETDURATION:4\n#EXTINF:4,\na.ts',
               b'#EXTM3U\n#EXT-X-STREAM-INF:BANDWIDTH=100\nlow.m3u8']
        for body in cases:
            with self.subTest(body=body),self.assertRaises(HLSPlanError):parse_media_playlist(body,BASE)

    def test_encryption_never_fetches_keys(self):
        for method in ('AES-128','SAMPLE-AES'):
            with self.assertRaisesRegex(HLSPlanError,'hls_encryption_pending'):
                parse_media_playlist(playlist(f'#EXT-X-KEY:METHOD={method},URI="https://secret.example/key"\n#EXTINF:4,\na.ts'),BASE)
        parse_media_playlist(playlist('#EXT-X-KEY:METHOD=NONE\n#EXTINF:4,\na.ts'),BASE)

    def test_unsafe_urls_have_sanitized_diagnostics(self):
        for url in ('file:///SECRET','https://user:SECRET@example.org/a','https://host.example:444/SECRET',
                    'https://host.example/a#SECRET','  https://host.example/SECRET'):
            with self.subTest(url=url),self.assertRaises(HLSPlanError) as caught:
                parse_media_playlist(playlist('#EXTINF:4,\n'+url),BASE)
            self.assertNotIn('SECRET',str(caught.exception))

    def test_malformed_and_nonfinite_durations(self):
        for duration in ('NaN','Infinity','-1','0','1e3','1.1234567890'):
            with self.subTest(duration=duration),self.assertRaises(HLSPlanError):
                parse_media_playlist(playlist('#EXTINF:'+duration+',\na.ts'),BASE)

    def test_target_rounding(self):
        parse_media_playlist(playlist('#EXTINF:4.499,\na.ts'),BASE)
        with self.assertRaisesRegex(HLSPlanError,'exceeds_target'):
            parse_media_playlist(playlist('#EXTINF:4.5,\na.ts'),BASE)

    def test_duplicate_and_incomplete_tags(self):
        for text in ('#EXT-X-TARGETDURATION:4\n#EXTINF:4,\na.ts',
                     '#EXTINF:4,\n#EXTINF:4,\na.ts','#EXTINF:4,',
                     '#EXT-X-MAP:URI="a",URI="b"\n#EXTINF:4,\na.ts',
                     '#EXTINF:4,\na.ts\n#EXT-X-MEDIA-SEQUENCE:1'):
            with self.subTest(text=text),self.assertRaises(HLSPlanError):parse_media_playlist(playlist(text),BASE)

    def test_bounded_count_and_bytes(self):
        with patch('drive_downloader.media_hls.MAX_SEGMENTS',1),self.assertRaises(HLSPlanError):
            parse_media_playlist(playlist('#EXTINF:4,\na.ts\n#EXTINF:4,\nb.ts'),BASE)
        with patch('drive_downloader.media_hls.MAX_PLAYLIST_BYTES',3),self.assertRaises(HLSPlanError):
            parse_media_playlist(b'#EXTM3U',BASE)

    def test_encoding_header_and_unknown_semantics(self):
        for body in (b'\xef\xbb\xbf#EXTM3U',b'\xff',b'#EXTM3U\x00',b' #EXTM3U',
                     playlist('#EXT-X-GAP\n#EXTINF:4,\na.ts')):
            with self.subTest(body=body),self.assertRaises(HLSPlanError):parse_media_playlist(body,BASE)

    def test_wall_clock_and_legacy_cache_hints_do_not_change_media_timeline(self):
        from drive_downloader.media_segment_store import SegmentInventory
        baseline=parse_media_playlist(playlist('#EXTINF:4,\na.ts\n#EXT-X-DISCONTINUITY\n#EXTINF:4,\nb.ts'),BASE)
        for stamp in ('2012-12-06T19:10:03+00:00','2012-12-06T19:10:03.123456789Z',
                      '2012-12-06T19:10:03','2012-12-06T19:10:03-03:30'):
            for hint in ('YES','NO'):
                content=(f'#EXT-X-ALLOW-CACHE:{hint}\n#EXT-X-PROGRAM-DATE-TIME:{stamp}\n'
                         f'#EXT-X-PROGRAM-DATE-TIME:{stamp}\n#EXTINF:4,\na.ts\n'
                         '#EXT-X-DISCONTINUITY\n#EXT-X-PROGRAM-DATE-TIME:2020-01-01T00:00:00Z\n#EXTINF:4,\nb.ts')
                plan=parse_media_playlist(playlist(content),BASE)
                self.assertEqual(plan,baseline)
                self.assertEqual(SegmentInventory._layout(plan)[2],SegmentInventory._layout(baseline)[2])

    def test_invalid_wall_clock_and_cache_metadata_fail_without_leaking_values(self):
        for stamp in ('SECRET','2023-02-29T00:00:00Z','2020-01-01T25:00:00Z',
                      '2020-01-01T00:00:00+24:00','2020-01-01T00:00:00+01:60',
                      '2020-01-01T00:00:00.1234567890Z',
                      '2020-01-01 00:00:00Z','2020-01-01T00:00:00Z,SECRET'):
            with self.subTest(stamp=stamp),self.assertRaisesRegex(HLSPlanError,'^hls_invalid_program_date_time$'):
                parse_media_playlist(playlist(f'#EXT-X-PROGRAM-DATE-TIME:{stamp}\n#EXTINF:4,\na.ts'),BASE)
        for hint in ('true','yes','', 'NO,SECRET'):
            with self.assertRaises(HLSPlanError):
                parse_media_playlist(playlist(f'#EXT-X-ALLOW-CACHE:{hint}\n#EXTINF:4,\na.ts'),BASE)
        with self.assertRaisesRegex(HLSPlanError,'duplicate'):
            parse_media_playlist(playlist('#EXT-X-ALLOW-CACHE:YES\n#EXT-X-ALLOW-CACHE:NO\n#EXTINF:4,\na.ts'),BASE)

    def test_integer_overflow(self):
        for text in ('#EXT-X-MEDIA-SEQUENCE:9223372036854775808\n#EXTINF:4,\na.ts',
                     '#EXTINF:4,\n#EXT-X-BYTERANGE:10@9223372036854775800\na.ts'):
            with self.assertRaises(HLSPlanError):parse_media_playlist(playlist(text),BASE)


class HLSFetchTests(unittest.TestCase):
    def test_redirected_base_and_pinned_transport_headers(self):
        from unittest.mock import Mock
        from tests.test_media_transport import Response
        from drive_downloader.media_transport import MediaMetadataTransport
        from drive_downloader.media_hls import fetch_media_playlist
        response=Response((playlist('#EXTINF:4,\na.ts'),))
        response.url='https://cdn.example/new/list.m3u8'
        client=Mock(open=Mock(return_value=response))
        plan=fetch_media_playlist(BASE,transport=MediaMetadataTransport(client))
        self.assertEqual(plan.segments[0].resource.url,'https://cdn.example/new/a.ts')
        self.assertEqual(client.open.call_args.args[1],{'Accept-Encoding':'identity'})
        self.assertTrue(response.closed)

    def test_http_errors_are_not_parsed_as_media(self):
        from unittest.mock import Mock
        from drive_downloader.media_hls import fetch_media_playlist
        for status in (206,403,429,503):
            transport=Mock(open=Mock(return_value=Mock(status=status,body=b'SECRET')))
            with self.assertRaisesRegex(HLSPlanError,'hls_manifest_http_status'):
                fetch_media_playlist(BASE,transport=transport)

    def test_default_transport_blocks_private_dns_before_connect(self):
        import socket
        from drive_downloader.http_transport import HTTPPolicyError
        from drive_downloader.media_hls import fetch_media_playlist
        answer=[(socket.AF_INET,socket.SOCK_STREAM,socket.IPPROTO_TCP,'',('127.0.0.1',443))]
        with patch('socket.getaddrinfo',return_value=answer),patch('socket.socket.connect') as connect:
            with self.assertRaises(HTTPPolicyError):fetch_media_playlist(BASE)
            connect.assert_not_called()


class GeneratedHLSPlanTests(unittest.TestCase):
    def test_actual_ffmpeg_ts_and_fragmented_mp4_manifests(self):
        import shutil
        import subprocess
        import tempfile
        from pathlib import Path
        ffmpeg=shutil.which('ffmpeg')
        if not ffmpeg:self.skipTest('Local FFmpeg fixture dependency absent')
        for segment_type in ('mpegts','fmp4'):
            with self.subTest(segment_type=segment_type),tempfile.TemporaryDirectory() as temporary:
                root=Path(temporary)
                subprocess.run([ffmpeg,'-hide_banner','-loglevel','error','-f','lavfi','-i',
                    'color=c=blue:s=32x24:r=4','-t','4','-c:v','mpeg4','-g','4',
                    '-f','hls','-hls_time','1','-hls_list_size','0',
                    '-hls_segment_type',segment_type,str(root/'index.m3u8')],
                    check=True,capture_output=True,timeout=15)
                plan=parse_media_playlist((root/'index.m3u8').read_bytes(),BASE)
                self.assertEqual(len(plan.segments),4)
                self.assertEqual(sum(s.duration for s in plan.segments),4)
                self.assertEqual(plan.segments[0].initialization is not None,segment_type=='fmp4')
