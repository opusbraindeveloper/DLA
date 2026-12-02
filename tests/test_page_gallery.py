from collections import Counter
from contextlib import closing
import hashlib
from pathlib import Path
import stat
from tempfile import TemporaryDirectory
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from drive_downloader import gallery_renderer
from drive_downloader.__main__ import _gallery_renderer
from drive_downloader.engine import Engine
from drive_downloader.errors import AppError
from drive_downloader.providers import ProviderRegistry
from tests.test_google_drive_api import wait_for_job
from tests.test_media_dash_av_queue import MemoryTransport


class InstalledGalleryRendererTests(unittest.TestCase):
    def test_frozen_linux_selects_installed_renderer_and_explicit_override(self):
        with patch('sys.platform', 'linux'), patch('sys.frozen', True, create=True), \
                patch.object(gallery_renderer, 'installed_renderer') as installed, \
                patch.object(gallery_renderer, 'GalleryRenderer') as explicit:
            self.assertIs(_gallery_renderer(SimpleNamespace()), installed.return_value)
            self.assertIs(_gallery_renderer(SimpleNamespace(gallery_runtime='/trial')), explicit.return_value)
            installed.assert_called_once_with()
            explicit.assert_called_once_with('/trial')

    def test_installed_runtime_must_be_in_root_owned_directories(self):
        runtime = gallery_renderer.INSTALLED_RUNTIME
        trusted = SimpleNamespace(st_mode=stat.S_IFDIR | 0o755, st_uid=0)
        for blocked in (None, SimpleNamespace(st_mode=stat.S_IFLNK, st_uid=0),
                        SimpleNamespace(st_mode=stat.S_IFDIR | 0o775, st_uid=0),
                        SimpleNamespace(st_mode=stat.S_IFDIR | 0o755, st_uid=1000)):
            with patch.object(Path, 'lstat', autospec=True) as lstat, \
                    patch.object(gallery_renderer, 'GalleryRenderer') as renderer:
                lstat.side_effect = lambda path: blocked if blocked is not None and path == runtime.parent else trusted
                if blocked is None:
                    self.assertIs(gallery_renderer.installed_renderer(), renderer.return_value)
                    renderer.assert_called_once_with(runtime)
                else:
                    self.assertIsNone(gallery_renderer.installed_renderer())
                    renderer.assert_not_called()


class PageGalleryTests(unittest.TestCase):
    def test_large_gallery_retains_its_selection_across_restart(self):
        resources = {f'https://cdn.example/{i}/photo.jpg?private=fixture': f'image {i}'.encode()
                     for i in range(75)}
        items = [{'url': url, 'kind': 'image', 'name': 'photo.jpg'} for url in resources]
        items.append({'url': 'https://www.youtube.com/embed/example', 'kind': 'embed', 'name': 'video'})
        with TemporaryDirectory() as temp:
            root = Path(temp)
            registry = ProviderRegistry(http_client=MemoryTransport(resources))
            with closing(Engine(root / 'tasks.db', registry)) as engine:
                review = engine.gallery_reviews.remember('https://album.example/', {'title': 'Album', 'items': items})
                for invalid in ([75], [0, 0], [True]):
                    with self.assertRaises(AppError):
                        engine.create_gallery(review, invalid, temp)
                indices = list(range(75))
                job = engine.create_gallery(review, indices, temp)
                self.assertEqual(engine.create_gallery(review, indices[::-1], temp)['id'], job['id'])
                self.assertEqual(len(engine.jobs()), 1)
            with closing(Engine(root / 'tasks.db', registry)) as engine:
                engine.start()
                wait_for_job(engine, job, 'completed')
                manifest = engine.files(job['id'], limit=100)['items']
                self.assertEqual(len(manifest), 75)
                self.assertTrue(all(row['path'].endswith('.jpg') for row in manifest))
                downloaded = [(Path(job['destination']) / row['path']).read_bytes() for row in manifest]
                self.assertEqual(Counter(downloaded), Counter(resources.values()))
                self.assertEqual(engine.jobs()[0]['provider'], 'page-gallery')
                self.assertNotIn('private=fixture', str(engine.download_plan(job['id']).to_dict()))

    def test_deferred_asset_origin_does_not_block_the_rest_of_the_gallery(self):
        resources = {'https://slow.example/first.png': b'first', 'https://fast.example/second.png': b'second'}
        items = [{'url': url, 'kind': 'image', 'name': url.rsplit('/', 1)[1]} for url in resources]
        with TemporaryDirectory() as temp, closing(Engine(
                Path(temp) / 'tasks.db', ProviderRegistry(http_client=MemoryTransport(resources)))) as engine:
            review = engine.gallery_reviews.remember('https://album.example/', {'title': 'Album', 'items': items})
            job = engine.create_gallery(review, [0, 1], temp)
            first = {'source_id': hashlib.sha256(next(iter(resources)).encode()).hexdigest()}
            engine._defer_provider(time.time() + 60, job, first)
            engine.start()
            until = time.monotonic() + 8
            while time.monotonic() < until and not (Path(job['destination']) / 'second.png').exists():
                time.sleep(.03)
            self.assertEqual((Path(job['destination']) / 'second.png').read_bytes(), b'second')
            self.assertFalse((Path(job['destination']) / 'first.png').exists())
            engine.db.execute('DELETE FROM recovery WHERE key=?', (engine._provider_key(job, first),))
            wait_for_job(engine, job, 'completed')
