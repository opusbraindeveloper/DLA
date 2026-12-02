import unittest
from drive_downloader.media_hls_metadata import declared_audio_codecs,apply_audio_codecs,remember_audio_codecs

MASTER='https://media.example/master.m3u8'
AUDIO='https://media.example/audio.m3u8?PRIVATE'


def manifest(codecs='avc1.42e01e,mp4a.40.2',extra=''):
    return ('#EXTM3U\n#EXT-X-MEDIA:TYPE=AUDIO,GROUP-ID="a",NAME="English",URI="audio.m3u8?PRIVATE"\n'
            '#EXT-X-STREAM-INF:AUDIO="a",CODECS="'+codecs+'"\nvideo.m3u8\n'+extra).encode()


class HLSCodecMetadataTests(unittest.TestCase):
    def test_declared_codec_maps_exact_rendition_and_manifest_only(self):
        codecs=declared_audio_codecs(manifest(),MASTER)
        self.assertEqual(codecs,{AUDIO:{'mp4a.40.2'}})
        row={'protocol':'m3u8_native','vcodec':'none','acodec':None,'manifest_url':MASTER,'url':AUDIO}
        wrong=dict(row,manifest_url='https://other.example/master.m3u8')
        wrong_url=dict(row,url=AUDIO+'changed')
        info={'formats':[row,wrong,wrong_url]}
        apply_audio_codecs(info,{(MASTER,url):value for url,value in codecs.items()})
        self.assertEqual(row['acodec'],'mp4a.40.2')
        self.assertIsNone(wrong['acodec']);self.assertIsNone(wrong_url['acodec'])

    def test_conflicting_or_missing_group_declaration_remains_unknown(self):
        for extra in ('#EXT-X-STREAM-INF:AUDIO="a",CODECS="avc1.42e01e,ac-3"\nv2.m3u8\n',
                      '#EXT-X-STREAM-INF:AUDIO="a"\nv2.m3u8\n'):
            codecs=declared_audio_codecs(manifest(extra=extra),MASTER)
            row={'protocol':'m3u8_native','vcodec':'none','manifest_url':MASTER,'url':AUDIO}
            apply_audio_codecs({'formats':[row]},{(MASTER,AUDIO):codecs[AUDIO]})
            self.assertNotIn('acodec',row)
        self.assertEqual(declared_audio_codecs(b'#EXTM3U\n#EXT-X-MEDIA:TYPE=AUDIO,GROUP-ID="a",URI="audio.m3u8?PRIVATE"',MASTER),{AUDIO:{None}})

    def test_unknown_or_multiple_audio_codecs_never_guess(self):
        for value in ('avc1.42e01e','avc1.42e01e,unknown','avc1.42e01e,mp4a.40.2,ec-3',
                      'unknown,mp4a.40.2'):
            self.assertEqual(declared_audio_codecs(manifest(value),MASTER),{AUDIO:{None}})

    def test_does_not_replace_known_metadata_or_infer_audio_track(self):
        hints={(MASTER,AUDIO):{'mp4a.40.2'}}
        rows=[{'protocol':protocol,'vcodec':video,'acodec':audio,'manifest_url':MASTER,'url':AUDIO}
              for protocol,video,audio in [('https','none',None),('m3u8_native',None,None),
                                         ('m3u8_native','none','none'),('m3u8_native','none','ac-3')]]
        originals=[dict(row) for row in rows]
        apply_audio_codecs({'formats':rows},hints)
        self.assertEqual(rows,originals)

    def test_malformed_oversized_or_unsafe_declaration_is_ignored(self):
        for body in (b'not HLS',b'\xff',b'x'*(2*1024*1024+1),
                     manifest().replace(b'GROUP-ID="a"',b'GROUP-ID="a",GROUP-ID="b"'),
                     manifest().replace(b'audio.m3u8?PRIVATE',b'file:///private'),
                     b'#EXTM3U\n'+b'x'*16385,
                     b'#EXTM3U\n'+b'\n'*20001):
            self.assertEqual(declared_audio_codecs(body,MASTER),{})

    def test_relative_renditions_use_response_url_base(self):
        self.assertEqual(declared_audio_codecs(manifest(),'https://cdn.example/new/master.m3u8'),
                         {'https://cdn.example/new/audio.m3u8?PRIVATE':{'mp4a.40.2'}})

    def test_redirect_alias_and_last_response_replace_old_hints(self):
        hints={};aliases={}
        request='https://origin.example/master'
        remember_audio_codecs(hints,aliases,manifest(),MASTER,request)
        self.assertEqual(hints[(request,AUDIO)],{'mp4a.40.2'})
        self.assertEqual(hints[(MASTER,AUDIO)],{'mp4a.40.2'})
        remember_audio_codecs(hints,aliases,b'not a usable master',MASTER,request)
        self.assertEqual(hints,{})

    def test_changed_redirect_evicts_previous_target_metadata(self):
        hints={};aliases={}
        request='https://origin.example/master'
        remember_audio_codecs(hints,aliases,manifest(),MASTER,request)
        remember_audio_codecs(hints,aliases,manifest('avc1.42e01e,ac-3'),
                              'https://new.example/master.m3u8',request)
        self.assertNotIn((MASTER,AUDIO),hints)
        self.assertNotIn((request,AUDIO),hints)
        self.assertEqual(hints[(request,'https://new.example/audio.m3u8?PRIVATE')],{'ac-3'})

    def test_refetching_prior_redirect_target_invalidates_origin_alias(self):
        hints={};aliases={}
        request='https://origin.example/master'
        remember_audio_codecs(hints,aliases,manifest(),MASTER,request)
        remember_audio_codecs(hints,aliases,b'not a usable master','https://new.example/master.m3u8',MASTER)
        self.assertEqual(hints,{})
