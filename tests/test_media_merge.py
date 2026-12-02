import hashlib
import os
from pathlib import Path
import shutil
import socket
import select
import subprocess
import tempfile
import threading
import unittest

from drive_downloader.media_merge import MergeBackend, MediaMergeError, merge_tracks, probe_tracks
from drive_downloader.media_process import WorkerError


@unittest.skipUnless(shutil.which('ffmpeg') and shutil.which('ffprobe'), 'Explicit local FFmpeg fixture dependency absent')
class MediaMergeTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(); self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.backend = MergeBackend(Path(shutil.which('ffmpeg')), Path(shutil.which('ffprobe')))
        for name, args in [('video.mkv', ['-f','lavfi','-i','color=c=red:s=32x24:r=4','-t','0.5','-c:v','ffv1']),
                           ('audio.wav', ['-f','lavfi','-i','sine=frequency=400:sample_rate=8000','-t','0.5','-c:a','pcm_s16le'])]:
            subprocess.run([str(self.backend.ffmpeg),'-hide_banner','-loglevel','error',*args,str(self.root/name)],
                           check=True,stdin=subprocess.DEVNULL,stdout=subprocess.DEVNULL,stderr=subprocess.PIPE,timeout=10)
        self.video = os.open(self.root/'video.mkv', os.O_RDONLY)
        self.audio = os.open(self.root/'audio.wav', os.O_RDONLY)
        self.output = os.open(self.root/'result.mkv', os.O_CREAT|os.O_EXCL|os.O_RDWR, 0o600)
        for fd in (self.video,self.audio,self.output): self.addCleanup(os.close,fd)

    def merge(self, **kwargs):
        return merge_tracks(self.backend,self.video,self.audio,self.output,max_output_bytes=kwargs.pop('max_output_bytes',1024*1024),**kwargs)

    def test_real_descriptor_only_merge_preserves_codecs_and_bytes_receipt(self):
        result=self.merge()
        self.assertFalse(result['transcoded'])
        self.assertEqual((result['video_codec'],result['audio_codec']),('ffv1','pcm_s16le'))
        data=(self.root/'result.mkv').read_bytes()
        self.assertEqual(result['sha256'],hashlib.sha256(data).hexdigest())
        self.assertEqual(result['bytes'],len(data))
        fd=os.open(self.root/'result.mkv',os.O_RDONLY)
        try: self.assertEqual(probe_tracks(self.backend,fd),[('video','ffv1'),('audio','pcm_s16le')])
        finally: os.close(fd)

    def test_wrong_tracks_rejected_and_output_stays_unpublished_empty(self):
        with self.assertRaises(MediaMergeError):
            merge_tracks(self.backend,self.audio,self.video,self.output,max_output_bytes=1024*1024)
        self.assertEqual(os.fstat(self.output).st_size,0)

    def test_cancel_and_timeout_leave_no_partial_output(self):
        cancel=threading.Event();cancel.set()
        with self.assertRaises(WorkerError) as caught: self.merge(cancel_event=cancel)
        self.assertEqual(caught.exception.code,'cancelled')
        with self.assertRaises(WorkerError): self.merge(timeout=.0001)
        self.assertEqual(os.fstat(self.output).st_size,0)

    def test_output_limit_is_not_reported_as_success(self):
        with self.assertRaises((MediaMergeError,WorkerError)): self.merge(max_output_bytes=1024)
        self.assertEqual(os.fstat(self.output).st_size,0)

    def test_existing_output_is_never_truncated(self):
        os.write(self.output,b'preserve')
        with self.assertRaises(MediaMergeError): self.merge()
        self.assertEqual((self.root/'result.mkv').read_bytes(),b'preserve')

    def test_manifest_cannot_fetch_external_files_or_network(self):
        # The demuxer allowlist rejects playlists before following their URLs.
        manifest=self.root/'list.m3u8'
        listener=socket.socket();self.addCleanup(listener.close)
        listener.bind(('127.0.0.1',0));listener.listen()
        manifest.write_text(f'#EXTM3U\n#EXTINF:1,\nhttp://127.0.0.1:{listener.getsockname()[1]}/private-token\n#EXT-X-ENDLIST\n')
        fd=os.open(manifest,os.O_RDONLY)
        try:
            with self.assertRaises(WorkerError) as caught: probe_tracks(self.backend,fd)
            self.assertNotIn('private-token',str(caught.exception))
            self.assertEqual(select.select([listener],[],[],0)[0],[])
        finally: os.close(fd)
