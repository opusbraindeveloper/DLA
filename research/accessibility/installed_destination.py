"""Check an installed transfer across removal and return of an isolated mount."""
from contextlib import closing
from pathlib import Path
import sqlite3


DESTINATION = Path('/mnt/dla-destination')
CONTROL = Path('/run/dla-destination-probe')
REPLACEMENT = b'dla-unrelated-volume-fixture\n'


def recover(control, db_path, activate, record, checkpoint, published, part, wait, receive_count):
    original, saved = checkpoint(record(), part, published, 'downloading')
    (control / 'project-dir').write_text(published.parent.name + '\n')

    def failure_count():
        with closing(sqlite3.connect(db_path.as_uri() + '?mode=ro', uri=True)) as db:
            return db.execute("SELECT count(*) FROM events WHERE kind='transfer_error'").fetchone()[0]

    def paused(after):
        row = record()
        if row['state'] in ('completed', 'failed'):
            raise RuntimeError('Transfer ended while the destination was unavailable')
        if row['state'] != 'pending' or row['job_state'] != 'paused' or failure_count() <= after:
            return None
        with closing(sqlite3.connect(db_path.as_uri() + '?mode=ro', uri=True)) as db:
            code = db.execute('''SELECT code FROM diagnostic_records JOIN jobs ON jobs.rowid=row_id
                                 WHERE table_name='jobs' AND field_name='error' AND jobs.id=?''',
                              (row['job_id'],)).fetchone()
        if code != ('destination_disconnected',):
            raise RuntimeError(f'Unexpected pause diagnostic: {code}')
        return row

    before = failure_count()
    (control / 'disconnect').touch(exist_ok=False)
    wait((control / 'disconnected').is_file, 8, 'destination mount replaced')
    removed = wait(lambda: paused(before), 12, 'download paused on destination removal')
    if removed['bytes'] != saved['durable_prefix_bytes'] or published.read_bytes() != REPLACEMENT:
        raise RuntimeError('Removal changed the durable checkpoint or replacement bytes')
    replacement = published.stat()
    before = failure_count()
    activate()
    rejected = wait(lambda: paused(before), 12, 'resume rejected on replacement volume')
    after = published.stat()
    if (rejected['bytes'] != removed['bytes'] or published.read_bytes() != REPLACEMENT or part.exists()
            or (after.st_dev, after.st_ino, after.st_mtime_ns)
            != (replacement.st_dev, replacement.st_ino, replacement.st_mtime_ns)):
        raise RuntimeError('DLA wrote to the replacement volume')

    (control / 'reconnect').touch(exist_ok=False)
    wait((control / 'reconnected').is_file, 8, 'original block device remounted')
    interrupted = record()
    restored, final_checkpoint = checkpoint(interrupted, part, published, 'pending', 'paused')
    if (restored.st_dev, restored.st_ino) != (original.st_dev, original.st_ino) or final_checkpoint != saved:
        raise RuntimeError('Original block device did not restore the saved staged file')
    received_before = receive_count()
    activate()
    final_checkpoint.update(paused_on_removal=True, wrong_volume_rejected=True,
                            replacement_file_preserved=True, manual_resume_on_restored_volume=True)
    return interrupted, restored, final_checkpoint, received_before
