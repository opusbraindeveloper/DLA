"""Measure actions against a large synthetic inventory in the installed window."""
from contextlib import closing
from functools import partial
from pathlib import Path
import runpy
import sqlite3
from time import monotonic


TITLE = 'Large tree fixture'
FIRST_PAGE = 'Include file image-00000.exr'
SECOND_PAGE = 'Include file image-00100.exr'
FOLDER = 'shots-01'
FILEROOT = 'image-00000.exr'
ROUNDS = 12


def benchmark_helpers():
    return runpy.run_path(str(Path(__file__).resolve().parents[1] / 'performance/large-tree.py'))


def seed_profile(db_path, destination):
    source = benchmark_helpers()
    with closing(sqlite3.connect(db_path)) as db, db:
        if db.execute('SELECT count(*) FROM jobs').fetchone() != (0,):
            raise RuntimeError('Large-tree fixture requires a fresh, stopped application')
        source['seed'](db, Path(destination), source='https://example.invalid/tree-fixture', title=TITLE)
        if db.execute('SELECT count(*) FROM files').fetchone() != (source['FILE_COUNT'],):
            raise RuntimeError('Synthetic inventory has an unexpected number of files')


def selected(db_path):
    with closing(sqlite3.connect(db_path.as_uri() + '?mode=ro', uri=True)) as db:
        return db.execute('SELECT selected FROM files WHERE job_id=? AND path=?', ('bench', FILEROOT)).fetchone()


def exercise(control, atspi, wait, db_path):
    def click(label, role=None):
        button = control(label, role or atspi.Role.PUSH_BUTTON, scroll=True, sensitive=True)
        if not button.get_action_iface().do_action(0):
            raise RuntimeError(f'Could not activate {label}')

    def row(label):
        return control(label, atspi.Role.CHECK_BOX, scroll=True, sensitive=True)

    def rows_in_table(item):
        for _ in range(10):
            if item is None:
                break
            if item.get_role() == atspi.Role.TABLE:
                return item.get_table_iface().get_n_rows()
            item = item.get_parent()
        raise RuntimeError('Tree item has no accessible table')

    click(('Downloads 1', 'Downloads'), atspi.Role.TOGGLE_BUTTON)
    control(TITLE, atspi.Role.HEADING, scroll=True)
    start = row(FIRST_PAGE)
    table_rows = [rows_in_table(start)]
    timings = {'next_page': [], 'previous_page': [], 'open_folder': [], 'parent_folder': []}

    def page(operation, label, marker):
        button = control(label, atspi.Role.PUSH_BUTTON, scroll=True, sensitive=True)
        started = monotonic()
        if not button.get_action_iface().do_action(0):
            raise RuntimeError(f'Could not activate {label}')
        item = marker()
        timings[operation].append(monotonic() - started)
        return item

    for _ in range(ROUNDS):
        second = page('next_page', 'Next page of folders and files', partial(row, SECOND_PAGE))
        table_rows.append(rows_in_table(second))
        first = page('previous_page', 'Previous page of folders and files', partial(row, FIRST_PAGE))
        table_rows.append(rows_in_table(first))

    for _ in range(ROUNDS):
        branch = page('open_folder', FOLDER, partial(row, 'Include file image-00201.exr'))
        table_rows.append(rows_in_table(branch))
        first = page('parent_folder', 'Parent folder', partial(row, FIRST_PAGE))
        table_rows.append(rows_in_table(first))

    if any(count < 1 or count > 101 for count in table_rows):
        raise RuntimeError(f'Unexpected number of accessible table rows: {table_rows}')
    if selected(db_path) != (1,):
        raise RuntimeError('Initial file selection differs from the fixture')
    before = monotonic()
    click(FIRST_PAGE, atspi.Role.CHECK_BOX)
    wait(lambda: selected(db_path) == (0,), 10, 'large-tree selection saved')
    selection_ms = (monotonic() - before) * 1000
    waits = benchmark_helpers()['measurements']
    return {'fixture_files': 20001, 'fixture_folders_including_root': 81,
            'actions': {action: waits(samples) for action, samples in timings.items()},
            'accessible_table_rows_max_including_optional_header': max(table_rows),
            'selection_saved_ms': round(selection_ms, 3), 'selection_control_persisted': True,
            'measurement': 'AT-SPI action dispatch to the enabled accessible row for the resulting page'}
