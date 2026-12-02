"""Verify exports from the installed window through its native save chooser."""
from contextlib import closing
import hashlib
from http.client import HTTPConnection
import json
from pathlib import Path
import socket
import sqlite3
import struct

from installed_orca_late import OPEN_LABEL, SOURCE_LABEL, find_control
from renderer_timing import wait


SOURCES = ('https://example.invalid/first.txt?token=report-fixture-key',
           'https://example.invalid/second.txt')
PORT = 18789


def reset_loopback_request():
    """Wait for the installed server to read a partial request, then reset TCP."""
    local = f'0100007F:{PORT:04X}'

    def incoming(peer):
        for line in Path('/proc/net/tcp').read_text().splitlines()[1:]:
            _, source, destination, state, queues, *rest = line.split()
            if (source, destination) == (local, peer):
                return state, int(queues.split(':')[1], 16), int(rest[4])
        return None

    with socket.create_connection(('127.0.0.1', PORT), timeout=4) as client:
        peer = f'0100007F:{client.getsockname()[1]:04X}'
        client.sendall(f'GET / HTTP/1.1\r\nHost: 127.0.0.1:{PORT}\r\n'.encode())

        def accepted_and_read():
            row = incoming(peer)
            return row is not None and row[:2] == ('01', 0) and row[2] != 0

        wait(accepted_and_read, 5, 'installed server read the partial request')
        client.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack('ii', 1, 0))
    wait(lambda: incoming(peer) is None, 5, 'aborted TCP connection closed')
    with closing(HTTPConnection('127.0.0.1', PORT, timeout=5)) as follow_up:
        follow_up.request('GET', '/')
        response = follow_up.getresponse()
        if response.status != 200 or not response.read():
            raise RuntimeError('Installed server did not serve the next request after TCP reset')
        return response.status


def exercise(application, atspi, control, type_text, read_text, db_path, target):
    def activate(name, role=None):
        button = control(name, role or atspi.Role.PUSH_BUTTON, scroll=True, sensitive=True)
        if not button.get_action_iface().do_action(0):
            raise RuntimeError(f'Could not activate {name}')

    def save_report(name):
        def dialog():
            app = application()
            if app is not None:
                for role in (atspi.Role.FILE_CHOOSER, atspi.Role.DIALOG):
                    match = find_control(app, atspi, 'Save report', role)
                    if match is not None:
                        return match

        chooser = wait(dialog, 15, 'native Save report dialog')
        path = Path(target) / name

        def filename():
            pending = [chooser]
            while pending:
                item = pending.pop()
                if item is None:
                    continue
                state = item.get_state_set()
                if not state.contains(atspi.StateType.SHOWING):
                    continue
                if (item.get_role() in (atspi.Role.ENTRY, atspi.Role.TEXT)
                        and state.contains(atspi.StateType.EDITABLE)
                        and read_text(atspi, item).endswith(path.suffix)):
                    return item
                pending.extend(item.get_child_at_index(index) for index in range(item.get_child_count()))

        entry = wait(filename, 8, 'native filename input')
        type_text(entry, str(path))
        wait(lambda: read_text(atspi, entry) == str(path), 5, 'save path entered')
        save = find_control(chooser, atspi, 'Save', atspi.Role.PUSH_BUTTON)
        if save is None or not save.get_action_iface().do_action(0):
            raise RuntimeError('Could not save the native report')
        wait(path.is_file, 15, f'{name} published')
        data = path.read_bytes()
        if not data or path.is_symlink():
            raise RuntimeError('Expected a nonempty regular report')
        return data

    def snapshot():
        with closing(sqlite3.connect(db_path.as_uri() + '?mode=ro', uri=True)) as db:
            db.row_factory = sqlite3.Row
            db.execute('BEGIN')
            batch = db.execute('SELECT id FROM batches').fetchone()
            jobs = [dict(row) for row in db.execute('SELECT id,state,index_complete FROM jobs ORDER BY id')]
            files = [dict(row) for row in db.execute('''SELECT id,job_id,path,state,size,bytes,verification,
                source_status,retired,selected,local_hash,md5,source_sha256,(error IS NOT NULL) error_present
                FROM files ORDER BY id''')]
            if batch is None or not jobs or not all(job['index_complete'] for job in jobs):
                return None
            items = [dict(row) for row in db.execute('''SELECT ordinal,job_id,status,(error IS NOT NULL) error_present
                FROM batch_items WHERE batch_id=? ORDER BY ordinal''', (batch['id'],))]
            schema = db.execute('PRAGMA user_version').fetchone()[0]
            return batch['id'], jobs, files, items, schema

    activate(('Downloads 0', 'Downloads'), atspi.Role.TOGGLE_BUTTON)
    activate(OPEN_LABEL)
    source = control(SOURCE_LABEL, atspi.Role.ENTRY)
    lines = '\n'.join(SOURCES)
    type_text(source, lines)
    wait(lambda: read_text(atspi, source).strip() == lines, 5, 'two source URLs entered')
    destination = control('Destination folder', atspi.Role.ENTRY, scroll=True)
    type_text(destination, target)
    wait(lambda: read_text(atspi, destination) == target, 5, 'batch destination entered')
    activate('Review links')
    activate('Save projects')
    batch_id, jobs, files, items, schema = wait(snapshot, 25, 'indexed batch with no transfers')
    if (len(jobs) != 2 or len(items) != 2 or {file['path'] for file in files} != {'first.txt', 'second.txt'}
            or any(file['bytes'] or file['state'] != 'pending' for file in files)):
        raise RuntimeError('Batch does not contain both unstarted file jobs')

    activate('Export full report')
    batch_data = save_report('batch.jsonl')
    rows = [json.loads(line) for line in batch_data.splitlines()]
    def records(kind):
        return [{key: value for key, value in row.items() if key != 'type'} for row in rows if row['type'] == kind]

    if (len(rows) != 8 or rows[0]['type'] != 'manifest' or rows[0]['batch_id'] != batch_id
            or rows[0]['version'] != 1 or records('item') != items
            or sorted(records('job'), key=lambda row: row['id']) != jobs
            or sorted(records('file'), key=lambda row: row['id']) != files
            or rows[-1] != {'type': 'end', 'complete': True, 'file_count': 2, 'job_count': 2}):
        raise RuntimeError('Exported JSONL does not match the indexed batch')

    activate('Settings', atspi.Role.TOGGLE_BUTTON)
    activate('Export support report')
    support_data = save_report('support.json')
    support = json.loads(support_data)
    if (set(support) != {'schema_version', 'application_version', 'database_schema', 'platform', 'states', 'diagnostics'}
            or support['schema_version'] != 1 or support['database_schema'] != schema or support['platform'] != 'linux'
            or support['states'] != {'jobs': {'ready': 2}, 'files': {'pending': 2}}):
        raise RuntimeError(f'Unexpected aggregate support report: {support}')
    if any(value.encode() in batch_data or value.encode() in support_data
           for value in ('example.invalid', 'report-fixture-key', target)):
        raise RuntimeError('An exported report contains a source link, access parameter, or destination')
    if any(value.encode() in support_data for value in (batch_id, *(job['id'] for job in jobs), 'first.txt', 'second.txt')):
        raise RuntimeError('The support report contains project identifiers or filenames')
    return {'batch': {'sha256': hashlib.sha256(batch_data).hexdigest(), 'records': len(rows),
                      'job_count': len(jobs), 'file_count': len(files), 'matches_database_snapshot': True},
            'support': {'sha256': hashlib.sha256(support_data).hexdigest(), 'states': support['states'],
                        'schema_version': support['schema_version'], 'database_schema': schema,
                        'private_fields_absent': True},
            'native_save_dialog_used_for_both': True, 'no_fixture_transfers_started': True}
