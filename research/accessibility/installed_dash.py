"""Exercise public DASH in the installed native window through AT-SPI controls."""
from contextlib import closing
import hashlib
import json
from pathlib import Path
import sqlite3
import subprocess

from installed_orca_late import BINARY, digest
from renderer_timing import wait

VECTOR = ('https://raw.githubusercontent.com/Dash-Industry-Forum/livesim2/'
          '2f5856d9e9b4cc79489bbf2625b430d2d8291b9c/cmd/livesim2/app/testdata/assets/testpic_2s_low_delay/Manifest.mpd')
EXPECTED_SHA256 = '385b506ffc739dab8140e9f98b371a63bebcbc6cfcd2bbc9e1d1e889a53ba1b0'


def exercise(control, atspi, type_text, text, move_to_last_option, database, target, *, restart=None, capture_runtime=None):
    def rows(sql):
        with closing(sqlite3.connect(database.as_uri() + '?mode=ro', uri=True)) as db:
            db.row_factory = sqlite3.Row
            return [dict(row) for row in db.execute(sql)]

    def click(name, role, *, prefix=False):
        item = control(name, role, sensitive=True, scroll=True, prefix=prefix)
        if not item.get_action_iface().do_action(0):
            raise RuntimeError(f'Could not activate {name!r}')

    def fill(name, value):
        entry = control(name, atspi.Role.ENTRY, scroll=True, sensitive=True)
        type_text(entry, value)
        wait(lambda: text(atspi, entry) == value, 8, f'typed text in {name}')

    click('Discover', atspi.Role.TOGGLE_BUTTON)
    fill('Public media page', VECTOR)
    click('Preview', atspi.Role.PUSH_BUTTON)
    drafts = wait(lambda: rows('SELECT source,catalog FROM media_drafts'), 110, 'public DASH preview')
    if len(drafts) != 1 or drafts[0]['source'] != VECTOR:
        raise RuntimeError('The media draft does not match the fixed public manifest')
    catalog = json.loads(drafts[0]['catalog'])
    formats = {fmt['format_id']: fmt for fmt in catalog['formats']}
    if (catalog['extractor'] != 'Generic' or formats['360']['video_codec'] != 'avc1.64001E'
            or formats['A48']['audio_codec'] != 'mp4a.40.2'):
        raise RuntimeError('The requested H.264/AAC public formats are unavailable')
    move_to_last_option(control('Mode', atspi.Role.COMBO_BOX, scroll=True))
    click('360 ·', atspi.Role.CHECK_BOX, prefix=True)
    click('A48 ·', atspi.Role.CHECK_BOX, prefix=True)
    fill('Destination folder', target)
    click('Save selection', atspi.Role.PUSH_BUTTON)
    selected = wait(lambda: rows('SELECT selection FROM media_drafts WHERE selection IS NOT NULL'),
                    20, 'saved audio and video selection')
    selection = json.loads(selected[0]['selection'])
    if selection['mode'] != 'combined' or selection['format_ids'] != ['360', 'A48'] or rows('SELECT id FROM jobs'):
        raise RuntimeError(f'Unexpected saved selection or job before activation: {selection}')
    click('Add to Downloads', atspi.Role.PUSH_BUTTON)
    jobs = wait(lambda: rows('SELECT id,name,state,destination FROM jobs'), 25, 'activated DASH job')
    if len(jobs) != 1 or jobs[0]['state'] != 'ready':
        raise RuntimeError(f'Activation did not create exactly one unstarted job: {jobs}')
    job = jobs[0]
    base = Path(job['destination']).resolve(strict=True)
    if base != Path(target) and base.parent != Path(target):
        raise RuntimeError('DASH job did not use the requested destination')
    click(('Downloads 1', 'Downloads'), atspi.Role.TOGGLE_BUTTON)
    click(job['name'], atspi.Role.TOGGLE_BUTTON, prefix=True)
    click('Download pending files', atspi.Role.PUSH_BUTTON)

    def finished():
        state = rows('SELECT state,error FROM jobs')[0]
        if state['state'] == 'failed':
            raise RuntimeError(f'DASH job failed: {state}')
        return state['state'] == 'completed'

    recovery = None
    if restart:
        video_track_key = 'dash:' + hashlib.sha256(selection['format_ids'][0].encode()).hexdigest()

        def segment_rows():
            return rows('SELECT id,track_key,path,bytes,local_hash,state FROM media_segments ORDER BY id')

        def checkpoint_ready():
            if finished():
                raise RuntimeError('DASH completed before the interruption checkpoint')
            if not rows("SELECT name FROM sqlite_master WHERE type='table' AND name='media_segments'"):
                return False
            segments = segment_rows()
            complete = [row for row in segments if row['state'] == 'completed']
            return (2 <= len(complete) < 5 and all(row['track_key'] == video_track_key for row in complete)
                    and rows("SELECT id FROM jobs WHERE state='running'") == [{'id': job['id']}])

        def snapshot():
            segments = segment_rows()
            current_jobs = rows('SELECT id,state FROM jobs')
            current_files = rows('SELECT path,state FROM files')
            if (current_jobs != [{'id': job['id'], 'state': 'running'}] or len(current_files) != 1
                    or current_files[0]['state'] in ('completed', 'failed')
                    or (base / current_files[0]['path']).exists()):
                raise RuntimeError('No incomplete DASH job at the recovery checkpoint')
            complete = {}
            for row in segments:
                if row['state'] != 'completed':
                    continue
                path = (base / row['path']).resolve(strict=True)
                if not path.is_relative_to(base):
                    raise RuntimeError('DASH staged resource escaped its destination')
                stat = path.stat()
                if stat.st_size != row['bytes'] or digest(path) != row['local_hash']:
                    raise RuntimeError('DASH segment bytes do not match the durable receipt')
                complete[row['id']] = row, (stat.st_dev, stat.st_ino, stat.st_mtime_ns, stat.st_ctime_ns)
            return complete

        wait(checkpoint_ready, 55, 'active DASH transfer and multiple completed resources')
        retained, recovery = restart(snapshot)
        if not 2 <= len(retained) < 5 or any(row['track_key'] != video_track_key for row, _ in retained.values()):
            raise RuntimeError('Expected an incomplete video track before the app restart')

        def resumed_with_new_resource():
            if finished():
                raise RuntimeError('DASH completed before recovered staging could be observed')
            return any(row['state'] == 'completed' and row['id'] not in retained for row in segment_rows())

        wait(resumed_with_new_resource, 80, 'automatic post-SIGKILL DASH continuation')
        resumed = snapshot()
        if any(resumed.get(key) != value for key, value in retained.items()):
            raise RuntimeError('Resumed job replaced or rewrote a completed DASH resource')
        recovery.update(durable_resource_count=len(retained),
                        durable_resource_bytes=sum(row['bytes'] for row, _ in retained.values()),
                        durable_resources=[dict(row, inode=identity[1]) for row, identity in retained.values()],
                        completed_resources_reused_without_local_rewrite=True,
                        automatic_resume_without_start_action=True)

    runtime = capture_runtime(finished) if capture_runtime else None
    wait(finished, 150, 'DASH assembly and publication')
    files = rows('SELECT path,state,bytes,local_hash,verification FROM files')
    if len(files) != 1 or files[0]['state'] != 'completed':
        raise RuntimeError(f'Expected exactly one completed DASH output: {files}')
    file = files[0]
    output = (base / file['path']).resolve(strict=True)
    if not output.is_relative_to(base):
        raise RuntimeError('DASH output escaped the selected destination')
    output_sha = digest(output)
    if (file['bytes'] != output.stat().st_size or output_sha != file['local_hash'] or output_sha != EXPECTED_SHA256
            or file['verification'] != 'local-assembly'):
        raise RuntimeError(f'DASH output differs from the earlier reference: {file}, SHA-256 {output_sha}')
    resources = rows('SELECT state,count(*) AS count,sum(bytes) AS bytes FROM media_segments GROUP BY state')
    if resources != [{'state': 'completed', 'count': 10, 'bytes': 210820}]:
        raise RuntimeError(f'Unexpected DASH segment receipts: {resources}')
    backend = BINARY.parent / '_internal/drive_downloader/backends/ffmpeg-linux-x86_64'
    probe = json.loads(subprocess.check_output(
        [str(backend / 'ffprobe'), '-v', 'error', '-count_frames',
         '-show_entries', 'format=duration:stream=codec_name,codec_type,nb_read_frames,sample_rate',
         '-of', 'json', str(output)], text=True, timeout=30))
    if ({(stream['codec_type'], stream['codec_name']) for stream in probe['streams']}
            != {('video', 'h264'), ('audio', 'aac')} or float(probe['format']['duration']) != 8.0):
        raise RuntimeError(f'Unexpected DASH audio/video stream layout: {probe}')
    subprocess.run([str(backend / 'ffmpeg'), '-v', 'error', '-xerror', '-i', str(output),
                    '-map', '0:v:0', '-map', '0:a:0', '-f', 'null', '-'], check=True, timeout=30)
    click(('Library 1', 'Library'), atspi.Role.TOGGLE_BUTTON)
    control(job['name'], atspi.Role.HEADING, prefix=True, scroll=True)
    return {'url': VECTOR, 'selected_formats': selection['format_ids'], 'selected_mode': selection['mode'],
            'candidate_formats': len(formats), 'saved_without_creating_job': True, 'explicit_start': True,
            'library_entry_visible': True, 'resources': resources,
            **({'interrupted_recovery': recovery} if recovery else {}),
            **({'observed_runtime': runtime} if runtime else {}),
            'published': {'file': output.name, 'bytes': output.stat().st_size, 'sha256': output_sha,
                          'streams': probe['streams'], 'duration': probe['format']['duration'],
                          'full_decode_passed': True}}
