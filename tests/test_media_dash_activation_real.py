import copy
import hashlib
import json
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest
import xml.etree.ElementTree as ET

from drive_downloader import v1_video_candidate as candidate
from drive_downloader.engine import Engine
from drive_downloader.errors import AppError
from drive_downloader.media_catalog import MediaFormat, MediaItem, MediaSelection
from drive_downloader.media_dash_activation import DASHVideoEvidence, DASHVideoExpected
from drive_downloader.media_dash_compatibility import (
    inspect_dash_initializations, verify_dash_output_descriptions,
)
from drive_downloader.media_merge import MergeBackend
from drive_downloader.media_service import MediaBackend
from drive_downloader.providers import ProviderRegistry


FFMPEG = shutil.which('ffmpeg')
FFPROBE = shutil.which('ffprobe')
NS = 'urn:mpeg:dash:schema:mpd:2011'
TAG = '{' + NS + '}'


def _period(root, index, color, color_metadata=False):
    directory = root / f'p{index}'
    directory.mkdir()
    command = [
        FFMPEG, '-v', 'error', '-f', 'lavfi', '-i',
        f'color=c={color}:size=64x48:rate=10:duration=1.6',
        '-c:v', 'libx264', '-pix_fmt', 'yuv420p', '-bf', '3', '-g', '8',
        '-keyint_min', '8', '-sc_threshold', '0',
        *(['-color_primaries', 'bt709', '-color_trc', 'bt709', '-colorspace', 'bt709']
          if color_metadata else []), '-f', 'dash',
        '-seg_duration', '0.8', str(directory / 'source.mpd')]
    result = subprocess.run(command, capture_output=True, timeout=20)
    if result.returncode:
        raise AssertionError(result.stderr.decode('utf-8', 'replace'))
    source = ET.parse(directory / 'source.mpd').getroot()
    adaptation = copy.deepcopy(source.find(f'{TAG}Period/{TAG}AdaptationSet'))
    base = ET.Element(TAG + 'BaseURL')
    base.text = f'p{index}/'
    adaptation.insert(0, base)
    return adaptation


def _fixture(root, *, color_metadata=False):
    ET.register_namespace('', NS)
    mpd = ET.Element(TAG + 'MPD', {
        'type': 'static', 'mediaPresentationDuration': 'PT3.2S'})
    for index, color, start in ((0, 'blue', 'PT0S'), (1, 'red', 'PT1.6S')):
        period = ET.SubElement(mpd, TAG + 'Period', {
            'id': f'p{index}', 'start': start, 'duration': 'PT1.6S'})
        period.append(_period(root, index, color, color_metadata))
    (root / 'manifest.mpd').write_bytes(
        ET.tostring(mpd, encoding='utf-8', xml_declaration=True))


def _catalog():
    item = MediaItem('Generic', 'clip', 'Clip', (
        MediaFormat('v', 'mp4', 'dash', video_codec='avc1.64001f',
                    audio_codec='none', drm=False),))
    return item, MediaSelection('Generic', 'clip', 'video', ('v',))


@unittest.skipUnless(FFMPEG and FFPROBE, 'FFmpeg fixture')
class DASHActivationRealEvidenceTests(unittest.TestCase):
    def test_real_local_remux_preserves_explicit_nclx_description(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            _fixture(root, color_metadata=True)
            init_path = next((root / 'p0').glob('init*.m4s'))
            expected = bytes.fromhex('6e636c7800010001000100')
            with init_path.open('rb') as init:
                proof = inspect_dash_initializations((init.fileno(),))
            self.assertEqual(proof.track.colour, expected)
            candidate.run_local_video_candidate(
                root, 'manifest.mpd', 'output.mp4', ffmpeg=FFMPEG, ffprobe=FFPROBE,
                max_output_bytes=2 * 1024 * 1024, timeout=60)
            with (root / 'output.mp4').open('rb') as output:
                verify_dash_output_descriptions(output.fileno(), 5, None, colour=expected)

    def test_real_v1_gate_and_coordinated_mutation_rejection(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            _fixture(root)
            receipt = candidate.run_local_video_candidate(
                root, 'manifest.mpd', 'output.mp4',
                ffmpeg=FFMPEG, ffprobe=FFPROBE,
                max_output_bytes=2 * 1024 * 1024, timeout=60)
            receipt_body = json.dumps(
                receipt, sort_keys=True, separators=(',', ':')).encode('ascii')
            (root / 'receipt.json').write_bytes(receipt_body)
            assembly = receipt['assembly']
            expected = DASHVideoExpected(
                hashlib.sha256(receipt_body).hexdigest(),
                receipt['manifest_sha256'], receipt['manifest_tree_sha256'],
                assembly['sha256'], assembly['packet_payloads_sha256'],
                assembly['packet_timing_sha256'],
                tuple(item['staged_sha256'] for item in receipt['period_bounds']),
                assembly['packets'], assembly['duration'])
            evidence = DASHVideoEvidence(
                root, 'manifest.mpd', 'output.mp4', 'receipt.json',
                receipt['retention']['run_id'], 'Generic', 'clip', 'v',
                'dash', 'v1-local-real', expected,
                MergeBackend(Path(FFMPEG), Path(FFPROBE)))
            engine = Engine(
                root / 'tasks.db', ProviderRegistry(),
                media_backend=MediaBackend(Path('/trusted/backend.whl')),
                dash_video_evidence=(evidence,))
            try:
                item, selection = _catalog()
                draft = engine.media_drafts.create('https://example.test/clip', item)
                draft = engine.media_drafts.select(
                    draft['id'], selection, expected_revision=1)
                issued = engine.media.dash_video_capability(
                    draft['id'], draft['revision'])
                job = engine.activate_media(
                    draft['id'], draft['revision'], str(root),
                    issued['activation_token'])
                self.assertIs(job['activation_accepted'], True)

                manifest = root / 'manifest.mpd'
                original_manifest = manifest.read_bytes()
                manifest.write_bytes(original_manifest + b' ')
                with self.assertRaises(AppError) as changed_manifest:
                    engine.media.dash_video_capability(
                        draft['id'], draft['revision'])
                self.assertEqual(changed_manifest.exception.code,
                                 'media_dash_video_unsupported')
                manifest.write_bytes(original_manifest)

                stale_token = engine.media.dash_video_capability(
                    draft['id'], draft['revision'])['activation_token']
                output = root / 'output.mp4'
                output.write_bytes(output.read_bytes() + b'altered')
                altered_sha256 = hashlib.sha256(output.read_bytes()).hexdigest()
                success_path = (root / receipt['retention']['relative_path'] /
                                'success.json')
                success = json.loads(success_path.read_text('ascii'))
                success['output_sha256'] = altered_sha256
                success_path.write_text(
                    json.dumps(success, sort_keys=True, separators=(',', ':')),
                    encoding='ascii')
                with self.assertRaises(AppError) as stale:
                    engine.activate_media(
                        draft['id'], draft['revision'], str(root), stale_token)
                self.assertEqual(stale.exception.code,
                                 'media_dash_evidence_stale')
                self.assertEqual(len(engine.db.rows('SELECT * FROM jobs')), 1)
            finally:
                engine.close()


if __name__ == '__main__':
    unittest.main()
