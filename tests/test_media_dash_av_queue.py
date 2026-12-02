"""Exercise the durable DASH A/V queue with real AVC/AAC and a memory transport."""
from contextlib import ExitStack, contextmanager
from dataclasses import replace
import hashlib
import io
import json
import multiprocessing
import os
from pathlib import Path
import signal
import sqlite3
import subprocess
import tempfile
import time
import unittest
from unittest.mock import patch
from urllib.parse import urlsplit
import xml.etree.ElementTree as ET

from requests import Response

from drive_downloader.engine import Engine
from drive_downloader.errors import AppError
from drive_downloader.http_transport import validate_url
from drive_downloader.media_catalog import MediaFormat, MediaItem, MediaSelection
from drive_downloader.media_dash import DASHPlanError, parse_mpd, plan_representation
from drive_downloader.media_dash_binding import DASHOrigin
from drive_downloader.media_dash_fetch import DASHLoadedPlans
from drive_downloader.media_dash_fetch_worker import fetch_resource
from drive_downloader.media_dash_jobs import _dash_open_anonymous
from drive_downloader.media_dash_reference import DASHMediaReference
from drive_downloader.media_dash_store import DASHInventory, layout
from drive_downloader.media_merge import MergeBackend
from drive_downloader.media_process import run_worker
from drive_downloader.media_service import MediaBackend
from drive_downloader.providers import ProviderRegistry
from drive_downloader.reports import support_summary
from drive_downloader.storage import publish_noreplace
from tests.test_media_dash_activation_real import FFMPEG, FFPROBE, TAG, _fixture


MANIFEST_URL = 'https://fixture.example/manifest.mpd'


class MemoryTransport:
    validate_url = staticmethod(validate_url)

    def __init__(self, resources):
        self.resources = resources

    def open(self, url, headers=None):
        body = self.resources[url]
        response = Response()
        response.url = url
        response.status_code = 200
        response.headers.update({'Content-Length': str(len(body)),
                                 'ETag': '"' + hashlib.sha256(body).hexdigest() + '"'})
        response.raw = io.BytesIO(body)
        return response


def _open_engine(root, resources):
    return Engine(root / 'tasks.db', ProviderRegistry(http_client=MemoryTransport(resources)),
                  media_backend=MediaBackend(Path('/trusted/backend.whl')),
                  media_merge_backend=MergeBackend(Path(FFMPEG), Path(FFPROBE)),
                  dash_remote_video_queue=True)


def _crash_worker(root, resources, job_id, catalog, loaded, mode):
    original_link, original_write = os.link, os.write

    def resolve(source, selection, *, format_id, **options):
        return _LocalReference(catalog, loaded[format_id])

    def terminate(parent=None):
        if parent is not None:
            os.fsync(parent)
        os.kill(os.getpid(), signal.SIGKILL)

    def publish(parent, part, final):
        if final != 'Clip.mp4':
            return publish_noreplace(parent, part, final)
        if mode == 'link':
            os.link(part, final, src_dir_fd=parent, dst_dir_fd=parent, follow_symlinks=False)
        else:
            assert publish_noreplace(parent, part, final)
        terminate(parent)

    def link(source, final, **options):
        original_link(source, final, **options)
        if final == 'Clip.mp4':
            terminate(options['dst_dir_fd'])

    def write(fd, data):
        if os.fstat(fd).st_nlink == 0:
            original_write(fd, data[:32])
            terminate()
        return original_write(fd, data)

    def remux(argv, request, **options):
        result = run_worker(argv, request, **options)
        if argv[0] == FFMPEG:
            output = os.fstat(int(argv[-4]))
            assert output.st_nlink == 0 and output.st_size > 0
            terminate()
        return result

    engine = _open_engine(root, resources)
    try:
        with ExitStack() as stack:
            stack.enter_context(patch('drive_downloader.media_dash_activation.resolve_dash', side_effect=resolve))
            if mode == 'anonymous':
                stack.enter_context(patch('drive_downloader.engine.os.link', side_effect=link))
            elif mode == 'partial-stage':
                stack.enter_context(patch('drive_downloader.media_hls_assembly.os.write', side_effect=write))
            elif mode == 'unverified-output':
                stack.enter_context(patch('drive_downloader.media_dash_final.run_worker', side_effect=remux))
            else:
                stack.enter_context(patch('drive_downloader.media_dash_jobs._dash_open_anonymous', return_value=None))
                stack.enter_context(patch('drive_downloader.storage.publish_noreplace', side_effect=publish))
            engine.start()
            engine.action(job_id, 'start')
            engine.stop.wait(20)
    finally:
        engine.close()


class _LocalReference:
    def __init__(self, catalog, loaded):
        self.catalog = catalog
        self.loaded = loaded

    def load_plans(self, **options):
        return self.loaded


@contextmanager
def _fixture_engine(root, *, single_period=False):
    _fixture(root)
    audio = root / 'a'
    audio.mkdir()
    tone = audio / 'tone.aac'
    subprocess.run([FFMPEG, '-v', 'error', '-f', 'lavfi', '-i',
                    'sine=frequency=440:sample_rate=48000', '-c:a', 'aac',
                    '-frames:a', '74', tone], check=True, timeout=20)
    subprocess.run([FFMPEG, '-v', 'error', '-i', tone, '-c:a', 'copy',
                    '-f', 'dash', '-seg_duration', '0.8', audio / 'source.mpd'],
                   check=True, timeout=20)
    manifest = ET.parse(root / 'manifest.mpd').getroot()
    periods = manifest.findall(TAG + 'Period')
    if single_period:
        manifest.remove(periods.pop())
        manifest.set('mediaPresentationDuration', periods[0].get('duration'))
    for period in periods:
        adaptation = ET.parse(audio / 'source.mpd').find(f'{TAG}Period/{TAG}AdaptationSet')
        adaptation.set('id', 'audio')
        representation = adaptation.find(TAG + 'Representation')
        representation.set('id', 'audio')
        template = representation.find(TAG + 'SegmentTemplate')
        for attribute in ('initialization', 'media'):
            template.set(attribute, template.get(attribute).replace('$RepresentationID$', '0'))
        base = ET.Element(TAG + 'BaseURL')
        base.text = 'a/'
        adaptation.insert(0, base)
        period.append(adaptation)
    body = ET.tostring(manifest)
    parsed = parse_mpd(body, MANIFEST_URL)
    loaded = {key: DASHLoadedPlans(tuple(plan_representation(rep)
                                        for rep in parsed.representations
                                        if dict(rep.metadata)['mimeType'].startswith(mime)), (),
                                   hashlib.sha256(body).hexdigest())
              for key, mime in (('v', 'video/'), ('a', 'audio/'))}
    resources = {resource.url: (root / urlsplit(resource.url).path.lstrip('/')).read_bytes()
                 for track in loaded.values() for plan in track.plans for seg in plan.segments
                 for resource in (seg.initialization, seg.resource)}
    resources[MANIFEST_URL] = body
    catalog = MediaItem('Generic', 'clip', 'Clip', (
        MediaFormat('v', 'mp4', 'dash', video_codec='avc1.64001f', audio_codec='none'),
        MediaFormat('a', 'm4a', 'dash', video_codec='none', audio_codec='mp4a.40.2')))
    selection = MediaSelection('Generic', 'clip', 'combined', ('a', 'v'))
    engine = _open_engine(root, resources)
    try:
        draft = engine.media_drafts.create('https://fixture.example/clip', catalog)
        draft = engine.media_drafts.select(draft['id'], selection, expected_revision=1)
        yield engine, draft, catalog, selection, loaded
    finally:
        engine.close()


@unittest.skipUnless(FFMPEG and FFPROBE, 'FFmpeg fixture')
class DASHAVQueueTests(unittest.TestCase):
    def test_video_reads_and_audio_revalidation_share_one_body_budget(self):
        for saved_etag in (None, '"before-reopen"'):
            with (self.subTest(saved_etag=saved_etag), tempfile.TemporaryDirectory() as directory,
                      _fixture_engine(Path(directory), single_period=True) as fixture):
                engine, draft, catalog, selection, loaded = fixture
                client = engine.provider.http_client
                resources = [resource for plans in loaded.values() for resource in layout(plans)[0]]
                logical_bytes = sum(len(client.resources[resource.url]) for resource in resources)
                open_resource = client.open
                reads = []

                def without_validator(url, headers=None):
                    response = open_resource(url, headers=headers)
                    response.headers.pop('ETag')
                    content = response.iter_content

                    def observe(chunk_size):
                        for chunk in content(chunk_size):
                            reads.append((url, len(chunk)))
                            yield chunk

                    response.iter_content = observe
                    return response

                with (patch('drive_downloader.media_dash_activation.resolve_dash') as resolve,
                      patch('drive_downloader.media_dash_jobs.MAX_DASH_REMOTE_TRANSFER_BYTES', logical_bytes),
                      patch.object(client, 'open', side_effect=without_validator)):
                    resolve.side_effect = lambda source, selected, *, format_id, **options: (
                        self.reference(catalog, loaded[format_id], selected, selection))
                    grant = engine.media.dash_video_capability(draft['id'], draft['revision'])
                    job = engine.activate_media(draft['id'], draft['revision'], directory, grant['activation_token'])
                    file, = engine.db.rows('SELECT id FROM files WHERE job_id=?', (job['id'],))
                    binding, resource = DASHInventory(engine.db).bind(file['id'], 'a', loaded['a'])[-1]
                    prefix = client.resources[resource.url][:23]
                    destination = Path(job['destination'])
                    part = destination / Path(binding['path']).parent / f'.gdd-{binding["id"]}.part'
                    part.parent.mkdir(parents=True, exist_ok=True)
                    part.write_bytes(prefix)
                    engine.db.execute('UPDATE media_segments SET bytes=?,prefix_hash=?,etag=? WHERE id=?',
                                      (len(prefix), hashlib.sha256(prefix).hexdigest(), saved_etag, binding['id']))
                    engine.start()
                    engine.action(job['id'], 'start')
                    self.wait_for_terminal(engine, job)

                consumed = sum(size for _, size in reads)
                if saved_etag is None:
                    self.assertEqual(engine.get(job['id'])['state'], 'completed')
                    self.assertTrue((destination / 'Clip.mp4').is_file())
                    self.assertEqual(consumed, logical_bytes)
                else:
                    self.assertEqual(engine.get(job['id'])['state'], 'failed')
                    self.assertFalse((destination / 'Clip.mp4').exists())
                    self.assertEqual([size for url, size in reads if url == resource.url], [len(prefix)])
                    self.assertLess(consumed, logical_bytes)
                    self.assertEqual(engine.db.rows(
                        "SELECT code FROM diagnostic_records WHERE table_name='files' AND field_name='error'"
                    ), [{'code': 'media_dash_resource_limit'}])

    def test_failed_dash_job_exports_only_known_support_codes(self):
        private = 'https://private.example/stream.mpd?sig=private-fixture-token'
        cases = {
            'dash_init_metadata_invalid': 'media_dash_configuration_unsupported',
            'dash_final_schedule_packet_mismatch': 'media_dash_timing_unsupported',
            'dash_resource_changed': 'media_dash_resource_changed',
            private: 'media_dash_assembly_failed',
        }
        for problem, code in cases.items():
            with (self.subTest(code=code), tempfile.TemporaryDirectory() as directory,
                  _fixture_engine(Path(directory), single_period=True) as fixture):
                engine, draft, catalog, selection, loaded = fixture
                with (patch('drive_downloader.media_dash_activation.resolve_dash') as resolve,
                      patch.object(engine, '_assemble_dash_job', side_effect=DASHPlanError(problem))):
                    resolve.side_effect = lambda source, selected, *, format_id, **options: (
                        self.reference(catalog, loaded[format_id], selected, selection))
                    grant = engine.media.dash_video_capability(draft['id'], draft['revision'])
                    job = engine.activate_media(draft['id'], draft['revision'], directory, grant['activation_token'])
                    engine.start()
                    engine.action(job['id'], 'start')
                    self.wait_for_terminal(engine, job)

                self.assertEqual(engine.get(job['id'])['state'], 'failed')
                self.assertEqual(engine.db.rows("""
                    SELECT code,params_json FROM diagnostic_records WHERE table_name='files' AND field_name='error'
                """), [{'code': code, 'params_json': '{}'}])
                support = support_summary(engine.db.path)
                self.assertEqual(support['diagnostics'], {code: 1, 'files_failed': 1})
                for value in (private, directory, grant['activation_token'], 'fixture.example', job['id']):
                    self.assertNotIn(value, json.dumps(support))
                self.assertEqual(list(Path(job['destination']).iterdir()), [])

    def test_single_period_av_grant_and_exact_publication(self):
        with tempfile.TemporaryDirectory() as directory, _fixture_engine(Path(directory), single_period=True) as fixture:
            engine, draft, catalog, selection, loaded = fixture
            with patch('drive_downloader.media_dash_activation.resolve_dash') as resolve:
                resolve.side_effect = lambda source, selected, *, format_id, **options: (
                    self.reference(catalog, loaded[format_id], selected, selection))
                grant = engine.media.dash_video_capability(draft['id'], draft['revision'])
                self.assertEqual(grant['dash_audio_video']['scope']['periods'], 1)
                job = engine.activate_media(draft['id'], draft['revision'], directory, grant['activation_token'])
                engine.start()
                engine.action(job['id'], 'start')
                self.wait_for_terminal(engine, job)

            self.assertEqual(engine.get(job['id'])['state'], 'completed',
                             engine.db.rows('SELECT state,error FROM files'))
            output = Path(job['destination']) / 'Clip.mp4'
            raw = subprocess.check_output([FFPROBE, '-v', 'error', '-count_packets',
                '-show_entries', 'stream=codec_name,start_time,duration,nb_read_packets',
                '-of', 'json', output], timeout=15)
            self.assertEqual([(s['codec_name'], s['start_time'], s['duration'], s['nb_read_packets'])
                              for s in json.loads(raw)['streams']],
                             [('h264', '0.000000', '1.600000', '16'),
                              ('aac', '0.000000', '1.600000', '75')])
            self.assertEqual(list(output.parent.iterdir()), [output])

    def test_library_copy_revalidates_saved_dash_and_publishes_a_new_file(self):
        with tempfile.TemporaryDirectory() as directory, _fixture_engine(Path(directory)) as fixture:
            engine, draft, catalog, selection, loaded = fixture
            with patch('drive_downloader.media_dash_activation.resolve_dash') as resolve:
                resolve.side_effect = lambda source, selected, *, format_id, **options: (
                    self.reference(catalog, loaded[format_id], selected, selection))
                grant = engine.media.dash_video_capability(draft['id'], draft['revision'])
                job = engine.activate_media(draft['id'], draft['revision'], directory, grant['activation_token'])
                engine.start()
                engine.action(job['id'], 'start')
                self.wait_for_terminal(engine, job)
                self.assertEqual(engine.get(job['id'])['state'], 'completed')
                original = Path(job['destination']) / 'Clip.mp4'
                original_bytes = original.read_bytes()
                saved = engine.db.rows('SELECT * FROM media_dash_video_jobs')
                version = engine.jobs()[0]['redownload_version']
                self.assertIsNotNone(version)
                with patch.object(engine.media, 'dash_remote', False):
                    self.assertIsNone(engine.jobs()[0]['redownload_version'])
                    with self.assertRaises(AppError) as unavailable:
                        engine.redownload_project(job['id'], version)
                    self.assertEqual(unavailable.exception.code, 'redownload_stale')
                resolve.reset_mock()
                with engine.guard:
                    engine.redownload_project(job['id'], version)
                    resolve.assert_not_called()
                    copy, = engine.db.rows('SELECT * FROM files WHERE retired=0')
                    self.assertEqual(copy['state'], 'pending')
                    self.assertIsNone(copy['local_hash'])
                    self.assertEqual(engine.db.rows('SELECT * FROM media_dash_video_jobs'), saved)
                self.wait_for_terminal(engine, job)
                self.assertEqual(engine.get(job['id'])['state'], 'completed',
                                 engine.db.rows('SELECT state,error FROM files'))
                self.assertEqual({call.kwargs['format_id'] for call in resolve.call_args_list}, {'v', 'a'})
                self.assertEqual(original.read_bytes(), original_bytes)
                self.assertEqual((original.parent / copy['path']).read_bytes(), original_bytes)

    def _crash(self, root, resources, job, catalog, loaded, mode):
        context = multiprocessing.get_context('spawn')
        process = context.Process(target=_crash_worker, args=(
            root, resources, job['id'], catalog, loaded, mode))
        process.start()
        try:
            process.join(15)
            self.assertEqual(process.exitcode, -signal.SIGKILL)
        finally:
            if process.is_alive():
                process.kill()
            process.join(5)
            process.close()

    def _require_anonymous_files(self, directory):
        fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY)
        try:
            anonymous = _dash_open_anonymous(fd)
        finally:
            os.close(fd)
        if anonymous is None:
            self.skipTest('Destination filesystem does not support anonymous files')
        os.close(anonymous)

    def _prepare_crash(self, root):
        with _fixture_engine(root) as fixture:
            engine, draft, catalog, selection, loaded = fixture
            resources = engine.provider.http_client.resources
            with patch('drive_downloader.media_dash_activation.resolve_dash') as resolve:
                resolve.side_effect = lambda source, selected, *, format_id, **options: (
                    self.reference(catalog, loaded[format_id], selected, selection))
                grant = engine.media.dash_video_capability(draft['id'], draft['revision'])
                job = engine.activate_media(draft['id'], draft['revision'], str(root),
                                            grant['activation_token'])
        return job, resources, catalog, loaded

    def test_sigkill_during_assembly_leaves_no_named_partial_and_preserves_unknown_files(self):
        for mode in ('partial-stage', 'unverified-output'):
            with self.subTest(mode=mode), tempfile.TemporaryDirectory() as directory:
                self._require_anonymous_files(directory)
                root = Path(directory)
                job, resources, catalog, loaded = self._prepare_crash(root)
                destination = Path(job['destination'])
                unknown = destination / ('.gdd-dash-output-1-' + 'a' * 32 + '.part')
                unknown.write_bytes(b'user bytes')
                self._crash(root, resources, job, catalog, loaded, mode)
                self.assertEqual(list(destination.rglob('*.part')), [unknown])
                self.assertFalse((destination / 'Clip.mp4').exists())
                engine = _open_engine(root, resources)
                try:
                    with patch('drive_downloader.media_dash_activation.resolve_dash') as resolve:
                        resolve.side_effect = lambda source, selected, *, format_id, **options: (
                            _LocalReference(catalog, loaded[format_id]))
                        engine.start()
                        self.wait_for_terminal(engine, job)
                    self.assertEqual(engine.get(job['id'])['state'], 'completed',
                                     engine.db.rows('SELECT state,error FROM files'))
                finally:
                    engine.close()
                self.assertEqual(unknown.read_bytes(), b'user bytes')
                self.assertEqual({path.name for path in destination.iterdir()}, {'Clip.mp4', unknown.name})

    def test_sigkill_recovers_same_published_inode_without_resolving_the_origin(self):
        for mode in ('rename', 'link', 'anonymous', 'replaced', 'modified'):
            with self.subTest(mode=mode), tempfile.TemporaryDirectory() as directory:
                if mode == 'anonymous':
                    self._require_anonymous_files(directory)
                root = Path(directory)
                job, resources, catalog, loaded = self._prepare_crash(root)
                self._crash(root, resources, job, catalog, loaded, mode)
                output = Path(job['destination']) / 'Clip.mp4'
                recorded = output.stat()
                self.assertEqual(recorded.st_nlink, 2 if mode == 'link' else 1)
                digest = hashlib.sha256(output.read_bytes()).hexdigest()
                with sqlite3.connect(root / 'tasks.db') as database:
                    state = database.execute('SELECT state,local_hash FROM files').fetchone()
                self.assertEqual(state, ('verifying', digest))
                if mode == 'replaced':
                    replacement = output.with_suffix('.replacement')
                    replacement.write_bytes(output.read_bytes())
                    os.utime(replacement, ns=(recorded.st_atime_ns, recorded.st_mtime_ns))
                    os.replace(replacement, output)
                    self.assertNotEqual(output.stat().st_ino, recorded.st_ino)
                if mode == 'modified':
                    with output.open('r+b') as stream:
                        first = stream.read(1)
                        stream.seek(0)
                        stream.write(bytes((first[0] ^ 1,)))
                    os.utime(output, ns=(recorded.st_atime_ns, recorded.st_mtime_ns))
                    self.assertEqual(output.stat().st_ino, recorded.st_ino)
                before_digest = hashlib.sha256(output.read_bytes()).hexdigest()
                before_reopen = output.stat()
                engine = _open_engine(root, {})
                try:
                    with patch('drive_downloader.media_dash_activation.resolve_dash',
                               side_effect=AssertionError('recovery resolved the origin')) as resolve:
                        engine.start()
                        self.wait_for_terminal(engine, job)
                        resolve.assert_not_called()
                    expected = 'failed' if mode in ('replaced', 'modified') else 'completed'
                    self.assertEqual(engine.get(job['id'])['state'], expected,
                                     engine.db.rows('SELECT state,error FROM files'))
                finally:
                    engine.close()
                self.assertEqual(output.stat().st_ino, before_reopen.st_ino)
                self.assertEqual(output.stat().st_nlink, 1)
                self.assertEqual(hashlib.sha256(output.read_bytes()).hexdigest(), before_digest)
                if expected == 'completed':
                    self.assertEqual(list(output.parent.iterdir()), [output])

    def test_changed_audio_layout_invalidates_the_grant_before_activation(self):
        with tempfile.TemporaryDirectory() as directory, _fixture_engine(Path(directory)) as fixture:
            engine, draft, catalog, selection, loaded = fixture
            with patch('drive_downloader.media_dash_activation.resolve_dash') as resolve:
                resolve.side_effect = lambda source, selected, *, format_id, **options: (
                    self.reference(catalog, loaded[format_id], selected, selection))
                grant = engine.media.dash_video_capability(draft['id'], draft['revision'])
                first, second = loaded['a'].plans
                changed = replace(first.segments[0], starts_with_sap=False)
                loaded['a'] = replace(loaded['a'], plans=(
                    replace(first, segments=(changed, *first.segments[1:])), second))
                with self.assertRaises(AppError) as failure:
                    engine.activate_media(draft['id'], draft['revision'], directory,
                                          grant['activation_token'])
            self.assertEqual(failure.exception.code, 'media_dash_evidence_stale')
            self.assertEqual(engine.db.rows('SELECT id FROM jobs'), [])
            self.assertEqual(list(Path(directory).glob('DLA-*')), [])

    def test_saved_pair_publishes_one_synchronized_mp4(self):
        with tempfile.TemporaryDirectory() as directory, _fixture_engine(Path(directory)) as fixture:
            engine, draft, catalog, selection, loaded = fixture
            transport = engine.provider.http_client
            manifest = parse_mpd(transport.resources[MANIFEST_URL], MANIFEST_URL)

            def supervised_reply(_, payload, **options):
                request = json.loads(payload)
                self.assertEqual(request['selection'], selection.to_dict())
                self.assertEqual(request['delivery'], 'dash')
                self.assertEqual(request['url'], 'https://fixture.example/clip')
                format_id = request['format_id']
                keys = {plan.representation_key for plan in loaded[format_id].plans}
                origins = tuple(DASHOrigin(MANIFEST_URL, rep.key, rep.period_id, rep.adaptation_id,
                                          rep.representation_id, manifest.tree_sha256)
                                for rep in manifest.representations if rep.key in keys)
                reference = DASHMediaReference(catalog, selection, MANIFEST_URL, format_id, origins)
                return json.dumps({'ok': True, 'catalog': catalog.to_dict(),
                                   'selection': selection.to_dict(), 'format_id': format_id,
                                   'transfer_url': MANIFEST_URL, 'delivery': 'dash',
                                   'dash_origins': reference.private_payload()}).encode()

            def fetch_reply(_, payload, **options):
                request = json.loads(payload)
                return json.dumps(fetch_resource(request['url'], offset=request.get('offset'),
                                                 length=request.get('length'), client=transport)).encode()

            with (patch('drive_downloader.media_discovery.run_worker', side_effect=supervised_reply) as resolver,
                  patch('drive_downloader.media_dash_fetch.run_worker', side_effect=fetch_reply)):
                grant = engine.media.dash_video_capability(draft['id'], draft['revision'])
                self.assertEqual(grant['dash_audio_video']['scope']['audio_format_id'], 'a')
                job = engine.activate_media(draft['id'], draft['revision'], directory,
                                            grant['activation_token'])
                self.assertTrue(job['activation_accepted'])
                self.assertEqual(job['state'], 'ready')
                plan = engine.download_plan(job['id']).to_dict()
                self.assertEqual((plan['provider'], plan['source_kind'], plan['index_complete']),
                                 ('media', 'file', True))
                self.assertEqual(plan['items'][0]['transfer_mode'], 'dash-assembly')
                self.assertEqual(plan['items'][0]['resume_policy'], 'verified-segments')
                self.assertIsNone(plan['items'][0]['resume_checkpoint_bytes'])
                exported = json.dumps(plan)
                for private in (MANIFEST_URL, grant['activation_token'], directory, 'fixture.example'):
                    self.assertNotIn(private, exported)
                engine.start()
                engine.action(job['id'], 'start')
                self.wait_for_terminal(engine, job)
                self.assertEqual([json.loads(call.args[1])['format_id'] for call in resolver.call_args_list],
                                 ['v', 'a'] * 3)
            output = Path(job['destination']) / 'Clip.mp4'
            self.assertEqual(engine.get(job['id'])['state'], 'completed',
                             engine.db.rows('SELECT state,error FROM files'))
            raw = subprocess.check_output([FFPROBE, '-v', 'error', '-count_packets',
                '-show_entries', 'stream=codec_name,codec_type,start_time,duration,nb_read_packets',
                '-of', 'json', output], timeout=15)
            streams = json.loads(raw)['streams']
            self.assertEqual([(s['codec_name'], s['start_time'], s['duration'], s['nb_read_packets'])
                              for s in streams],
                             [('h264', '0.000000', '3.200000', '32'),
                              ('aac', '0.000000', '3.200000', '150')])
            self.assertEqual(len(engine.db.rows('SELECT track_key FROM media_dash_plans')), 2)
            self.assertEqual(list(Path(job['destination']).iterdir()), [output])

    def reference(self, catalog, loaded, selected, expected):
        self.assertEqual(selected, expected)
        return _LocalReference(catalog, loaded)

    def wait_for_terminal(self, engine, job):
        deadline = time.monotonic() + 15
        while engine.get(job['id'])['state'] == 'running' and time.monotonic() < deadline:
            time.sleep(0.025)
