"""Library copies through the actual direct, paired and HLS writers."""
from contextlib import closing
import hashlib
from pathlib import Path
import shutil
import sqlite3
import subprocess
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from drive_downloader.engine import Engine
from drive_downloader.errors import AppError
from drive_downloader.media_catalog import MediaFormat, MediaItem, MediaSelection
from drive_downloader.media_hls import parse_media_playlist
from drive_downloader.media_merge import MergeBackend
from drive_downloader.media_reference import DirectMediaReference
from drive_downloader.media_service import MediaBackend
from drive_downloader.providers import ProviderRegistry
from tests.test_google_drive_api import wait_for_job
from tests.test_media_dash_av_queue import MemoryTransport


ORIGIN = 'https://library.example'
BACKEND = MediaBackend(Path('/trusted/backend.whl'))
FFMPEG, FFPROBE = shutil.which('ffmpeg'), shutil.which('ffprobe')


class MediaLibraryTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.resources = {}

    def open_engine(self, merge=None, backend=BACKEND):
        return closing(Engine(self.root / 'tasks.db', ProviderRegistry(http_client=MemoryTransport(self.resources)),
                              media_backend=backend, media_merge_backend=merge))

    def activate(self, engine, formats, mode):
        catalog = MediaItem('Generic', 'clip', 'Clip', formats)
        selection = MediaSelection('Generic', 'clip', mode, tuple(fmt.format_id for fmt in formats))
        draft = engine.media_drafts.create(ORIGIN + '/page', catalog)
        draft = engine.media_drafts.select(draft['id'], selection, expected_revision=1)
        job = engine.activate_media(draft['id'], draft['revision'], str(self.root))
        return job, catalog, selection

    def active_file(self, engine):
        item, = engine.db.rows('SELECT * FROM files WHERE retired=0')
        return item

    def start_redownload(self, engine, job):
        old = self.active_file(engine)
        version = engine.jobs()[0]['redownload_version']
        self.assertEqual(version, str(old['id']))
        original = Path(job['destination']) / old['path']
        preserved = original.read_bytes()
        with engine.guard:
            engine.redownload_project(job['id'], version)
            new = self.active_file(engine)
            self.assertEqual(new['state'], 'pending')
            self.assertNotEqual((new['id'], new['path']), (old['id'], old['path']))
            self.assertIsNone(new['local_hash'])
            self.assertIsNone(new['etag'])
        return old, new, original, preserved

    def completed_copy(self, engine, job, previous):
        old, new, original, preserved = previous
        wait_for_job(engine, job, 'completed')
        completed = self.active_file(engine)
        self.assertEqual(completed['id'], new['id'])
        data = (Path(job['destination']) / completed['path']).read_bytes()
        self.assertEqual(hashlib.sha256(data).hexdigest(), completed['local_hash'])
        self.assertEqual(original.read_bytes(), preserved)
        archived = engine.db.rows('SELECT retired,local_hash FROM files WHERE id=?', (old['id'],))
        self.assertEqual(archived, [{'retired': 1, 'local_hash': old['local_hash']}])
        return data

    def test_direct_reopens_and_uses_the_immutable_selection(self):
        body = b'owned complete bytes'
        self.resources[ORIGIN + '/clip'] = body
        with self.open_engine() as engine:
            job, catalog, selection = self.activate(
                engine, (MediaFormat('clip', 'mp4', 'https', video_codec='avc1', audio_codec='aac'),), 'combined')
            engine.media.remove(*engine.db.rows('SELECT draft_id,revision FROM media_jobs')[0].values())
            reference = DirectMediaReference(catalog, selection, ORIGIN + '/clip')
            with patch('drive_downloader.media_provider.resolve_direct', return_value=reference):
                engine.start()
                engine.action(job['id'], 'start')
                wait_for_job(engine, job, 'completed')
        with self.open_engine(backend=None) as disabled:
            self.assertIsNone(disabled.jobs()[0]['redownload_version'])
            with self.assertRaises(AppError) as unavailable:
                disabled.redownload_project(job['id'], str(self.active_file(disabled)['id']))
            self.assertEqual(unavailable.exception.code, 'redownload_stale')
        with self.open_engine() as engine:
            with patch('drive_downloader.media_provider.resolve_direct', return_value=reference) as resolve:
                previous = self.start_redownload(engine, job)
                resolve.assert_not_called()
                engine.start()
                self.assertEqual(self.completed_copy(engine, job, previous), body)
                self.assertEqual(resolve.call_args.args[1], selection)

    @unittest.skipUnless(FFMPEG and FFPROBE, 'FFmpeg fixture')
    def test_paired_progress_reports_track_checkpoints_before_publication(self):
        merge = MergeBackend(Path(FFMPEG), Path(FFPROBE))
        formats = (MediaFormat('video', 'mkv', 'https', video_codec='ffv1', audio_codec='none'),
                   MediaFormat('audio', 'wav', 'https', video_codec='none', audio_codec='pcm_s16le'))
        with self.open_engine(merge) as engine:
            job, _, _ = self.activate(engine, formats, 'combined')
            engine.db.execute("UPDATE jobs SET state='running' WHERE id=?", (job['id'],))
            engine.db.execute("UPDATE media_tracks SET size=20,bytes=10 WHERE ordinal=0")
            snapshot = engine.jobs()[0]
            self.assertEqual(snapshot['downloaded_bytes'], 0)
            self.assertEqual(snapshot['track_progress'], {'bytes': 10, 'total_bytes': None, 'assembling': False})
            engine.db.execute("UPDATE media_tracks SET size=15 WHERE ordinal=1")
            self.assertEqual(engine.jobs()[0]['track_progress']['total_bytes'], 35)
            engine.db.execute("UPDATE media_tracks SET bytes=size,state='completed'")
            self.assertTrue(engine.jobs()[0]['track_progress']['assembling'])
            engine.db.execute("UPDATE files SET size=40,bytes=40,state='completed'")
            snapshot = engine.jobs()[0]
            self.assertNotIn('track_progress', snapshot)
            self.assertEqual((snapshot['downloaded_bytes'], snapshot['total_bytes']), (40, 40))

    @unittest.skipUnless(FFMPEG and FFPROBE, 'FFmpeg fixture')
    def test_paired_redownload_creates_fresh_tracks_atomically(self):
        merge = MergeBackend(Path(FFMPEG), Path(FFPROBE))
        formats = (MediaFormat('video', 'mkv', 'https', video_codec='ffv1', audio_codec='none'),
                   MediaFormat('audio', 'wav', 'https', video_codec='none', audio_codec='pcm_s16le'))
        for fmt, input_source, codec in (
                (formats[0], 'color=c=red:s=32x24:r=4', 'ffv1'),
                (formats[1], 'sine=frequency=400:sample_rate=8000', 'pcm_s16le')):
            path = self.root / (fmt.format_id + '.' + fmt.extension)
            subprocess.run([FFMPEG, '-v', 'error', '-f', 'lavfi', '-i', input_source, '-t', '0.5',
                            '-c', codec, path], check=True, capture_output=True, timeout=10)
            self.resources[ORIGIN + '/' + fmt.format_id] = path.read_bytes()
        with self.open_engine(merge) as engine:
            job, catalog, selection = self.activate(engine, formats, 'combined')

            def resolve(source, selected, *, format_id, **options):
                return DirectMediaReference(catalog, selected, ORIGIN + '/' + format_id, format_id)

            with patch('drive_downloader.media_provider.resolve_direct', side_effect=resolve):
                engine.start()
                engine.action(job['id'], 'start')
                wait_for_job(engine, job, 'completed')
                old_id = self.active_file(engine)['id']
                engine.db.execute("CREATE TRIGGER fail_track BEFORE INSERT ON media_tracks "
                                  "BEGIN SELECT RAISE(ABORT, 'fixture'); END")
                with self.assertRaises(sqlite3.IntegrityError):
                    engine.redownload_project(job['id'], str(old_id))
                self.assertEqual(engine.get(job['id'])['state'], 'completed')
                self.assertEqual(self.active_file(engine)['id'], old_id)
                engine.db.execute('DROP TRIGGER fail_track')
                with engine.guard:
                    previous = self.start_redownload(engine, job)
                    new_id = previous[1]['id']
                    tracks = engine.db.rows('SELECT path,state,bytes FROM media_tracks WHERE file_id=? ORDER BY ordinal',
                                            (new_id,))
                    self.assertEqual(tracks, [{'path': f'.gdd-media-{new_id}/track-{ordinal}',
                                              'state': 'pending', 'bytes': 0} for ordinal in (0, 1)])
                self.assertTrue(self.completed_copy(engine, job, previous))
                self.assertEqual(self.active_file(engine)['verification'], 'local-assembly')

    def hls_plan(self):
        manifest = self.root / 'index.m3u8'
        subprocess.run([FFMPEG, '-v', 'error', '-f', 'lavfi', '-i', 'color=c=blue:s=32x24:r=4',
                        '-t', '2', '-c:v', 'libx264', '-g', '4', '-f', 'hls', '-hls_time', '1',
                        '-hls_list_size', '0', manifest], check=True, capture_output=True, timeout=10)
        for path in self.root.glob('*.ts'):
            self.resources[ORIGIN + '/' + path.name] = path.read_bytes()
        return parse_media_playlist(manifest.read_bytes(), ORIGIN + '/index.m3u8')

    @unittest.skipUnless(FFMPEG and FFPROBE, 'FFmpeg fixture')
    def test_hls_redownload_fetches_new_segments(self):
        merge = MergeBackend(Path(FFMPEG), Path(FFPROBE))
        plan = self.hls_plan()
        formats = (MediaFormat('hls', 'mp4', 'm3u8_native', video_codec='h264', audio_codec='none'),)
        with self.open_engine(merge) as engine:
            job, _, _ = self.activate(engine, formats, 'video')
            with patch('drive_downloader.media_provider.DirectMediaProvider.resolve_hls_plan', return_value=plan) as resolve:
                engine.start()
                engine.action(job['id'], 'start')
                wait_for_job(engine, job, 'completed')
                previous = self.start_redownload(engine, job)
                self.assertTrue(self.completed_copy(engine, job, previous))
                self.assertEqual(resolve.call_count, 2)
                self.assertEqual(self.active_file(engine)['verification'], 'local-assembly')

    @unittest.skipUnless(FFMPEG and FFPROBE, 'FFmpeg fixture')
    def test_mixed_pair_redownload_rebuilds_segmented_and_direct_tracks(self):
        merge = MergeBackend(Path(FFMPEG), Path(FFPROBE))
        plan = self.hls_plan()
        audio = self.root / 'audio.wav'
        subprocess.run([FFMPEG, '-v', 'error', '-f', 'lavfi', '-i', 'sine=frequency=400:sample_rate=8000',
                        '-t', '2', '-c', 'pcm_s16le', audio], check=True, capture_output=True, timeout=10)
        self.resources[ORIGIN + '/audio'] = audio.read_bytes()
        formats = (MediaFormat('hls', 'mp4', 'm3u8_native', video_codec='h264', audio_codec='none'),
                   MediaFormat('audio', 'wav', 'https', video_codec='none', audio_codec='pcm_s16le'))
        with self.open_engine(merge) as engine:
            job, catalog, selection = self.activate(engine, formats, 'combined')
            reference = DirectMediaReference(catalog, selection, ORIGIN + '/audio', 'audio')
            with (patch('drive_downloader.media_provider.DirectMediaProvider.resolve_hls_plan', return_value=plan) as hls,
                  patch('drive_downloader.media_provider.resolve_direct', return_value=reference) as direct):
                engine.start()
                engine.action(job['id'], 'start')
                wait_for_job(engine, job, 'completed')
                previous = self.start_redownload(engine, job)
                self.assertTrue(self.completed_copy(engine, job, previous))
                self.assertEqual((hls.call_count, direct.call_count), (2, 2))
                self.assertEqual(self.active_file(engine)['verification'], 'local-assembly')
