"""Exercise the installed YouTube review with a real, short NASA/JPL clip."""
from contextlib import closing
from hashlib import file_digest
import json
from pathlib import Path
import re
import sqlite3
import subprocess

from installed_orca_late import BINARY


SOURCE = 'https://www.youtube.com/watch?v=LtTv1rUixiY'
TITLE = 'Mastcam-Z Video of Ingenuity Taking Off and Landing'


def completed_file(db_path, target):
    with closing(sqlite3.connect(db_path.as_uri() + '?mode=ro', uri=True)) as db:
        db.row_factory = sqlite3.Row
        rows = db.execute('''SELECT j.name,j.destination,f.path,f.local_hash,m.selection
            FROM jobs j JOIN files f ON f.job_id=j.id JOIN media_jobs m ON m.job_id=j.id
            WHERE j.state='completed' AND f.state='completed' ''').fetchall()
    if len(rows) != 1:
        return None
    row = dict(rows[0])
    path = Path(row['destination'], row['path'])
    if not path.is_file() or not path.is_relative_to(target):
        raise RuntimeError('The completed video is outside the chosen destination')
    with path.open('rb') as stream:
        checksum = file_digest(stream, 'sha256').hexdigest()
    if checksum != row['local_hash']:
        raise RuntimeError('The stored SHA-256 does not match the downloaded video')
    return {'name': row['name'], 'sha256': checksum, 'bytes': path.stat().st_size,
            'selection': json.loads(row['selection']), 'filename': path.name}


def transfer_progress(db_path):
    with closing(sqlite3.connect(db_path.as_uri() + '?mode=ro', uri=True)) as db:
        data = {}
        for table, columns in (('jobs', 'state,error'), ('files', 'state,bytes,attempts,error'),
                               ('media_tracks', 'state,bytes,error')):
            rows = db.execute(f'SELECT {columns} FROM {table} LIMIT 8')
            data[table] = [list(row[:-1]) + [row[-1] if row[-1] is None or
                           re.fullmatch(r'[a-z][a-z0-9_]{1,80}', row[-1]) else 'detail omitted']
                           for row in rows]
        data['selections'] = [{key: selection[key] for key in ('mode', 'format_ids')}
                              for (raw,) in db.execute('SELECT selection FROM media_jobs LIMIT 4')
                              for selection in (json.loads(raw),)]
    return data


def exercise(control, atspi, type_text, read_text, choose_keys, wait, db_path, target, *, mode='video'):
    source = control('Paste a link or drag it here', atspi.Role.ENTRY, scroll=True)
    type_text(source, SOURCE)
    wait(lambda: read_text(atspi, source) == SOURCE, 5, 'YouTube link in the shared URL field')
    control('Review', atspi.Role.PUSH_BUTTON, sensitive=True).get_action_iface().do_action(0)
    control(TITLE, atspi.Role.HEADING, scroll=True)

    mode_control = control('What to download', atspi.Role.COMBO_BOX, scroll=True)
    mode_keys = ('End',) if mode == 'combined' else ('Home', 'Down', 'Down')
    choose_keys(mode_control, *mode_keys)
    quality = control('Quality and format', atspi.Role.COMBO_BOX, scroll=True, sensitive=True)
    choose_keys(quality, 'End')
    destination = control('Destination folder', atspi.Role.ENTRY, scroll=True)
    type_text(destination, target)
    wait(lambda: read_text(atspi, destination) == target, 5, 'YouTube download destination')
    control('Download', atspi.Role.PUSH_BUTTON, scroll=True, sensitive=True).get_action_iface().do_action(0)

    try:
        result = wait(lambda: completed_file(db_path, target), 110 if mode == 'combined' else 70,
                      'installed YouTube download')
    except RuntimeError as error:
        error.add_note(f'Queue at end of observation: {transfer_progress(db_path)}')
        raise
    if result['selection']['mode'] != mode or result['selection']['media_id'] != 'LtTv1rUixiY':
        raise RuntimeError('The installed queue did not retain the chosen video selection')
    path = next(Path(target).rglob(result['filename']))
    tools = BINARY.parent / '_internal/drive_downloader/backends/ffmpeg-linux-x86_64'
    media = json.loads(subprocess.check_output([str(tools / 'ffprobe'), '-v', 'error', '-show_entries',
        'stream=codec_name,codec_type,width,height:format=format_name,duration', '-of', 'json', str(path)], timeout=15))
    streams = media['streams']
    tracks = sorted(stream['codec_type'] for stream in streams)
    expected = ['audio', 'video'] if mode == 'combined' else ['video']
    if tracks != expected or next(stream for stream in streams if stream['codec_type'] == 'video')['height'] != 144:
        raise RuntimeError(f'Unexpected installed output tracks: {streams}')
    subprocess.run([str(tools / 'ffmpeg'), '-v', 'error', '-xerror', '-i', str(path), '-f', 'null', '-'],
                   check=True, timeout=20)
    return result | {'source': SOURCE, 'full_decode_passed': True, 'media': media}
