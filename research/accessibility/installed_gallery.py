"""Verify a public page, selected files and independent hashes in installed DLA."""
from contextlib import closing
from hashlib import file_digest
from pathlib import Path
import sqlite3


def completed(db_path, target, expected):
    with closing(sqlite3.connect(db_path.as_uri() + '?mode=ro', uri=True)) as db:
        db.row_factory = sqlite3.Row
        rows = db.execute("""SELECT j.id,j.name,j.destination,f.path,f.local_hash
            FROM jobs j JOIN files f ON f.job_id=j.id
            WHERE j.state='completed' AND j.source LIKE 'gallery:%' AND f.state='completed'""").fetchall()
    if len(rows) != len(expected):
        return None
    if len({row['id'] for row in rows}) != 1 or {row['path'] for row in rows} != set(expected):
        raise RuntimeError('Installed DLA did not retain exactly the selected files in one project')
    destination = Path(rows[0]['destination'])
    if not destination.is_relative_to(target) or {path.name for path in destination.iterdir()} != set(expected):
        raise RuntimeError('The chosen destination differs from the published gallery')
    files = {}
    for row in rows:
        path = destination / row['path']
        with path.open('rb') as stream:
            digest = file_digest(stream, 'sha256').hexdigest()
        size = path.stat().st_size
        if (digest != row['local_hash'] or digest != expected[path.name]['sha256']
                or size != expected[path.name]['bytes']):
            raise RuntimeError(f'The installed download differs from the independent reference: {path.name}')
        files[path.name] = {'sha256': digest, 'bytes': size}
    return {'name': rows[0]['name'], 'files': files}


def checkboxes(application, atspi):
    root = application()
    root.clear_cache()
    pending = [root]
    names = set()
    while pending:
        item = pending.pop()
        if item is None:
            continue
        if item.get_role() == atspi.Role.CHECK_BOX:
            if name := item.get_name():
                names.add(name)
        pending.extend(item.get_child_at_index(index) for index in range(item.get_child_count()))
    return names


def review_diagnostic(application, atspi):
    root = application()
    root.clear_cache()
    pending = [root]
    labels = []
    for _ in range(350):
        if not pending:
            break
        item = pending.pop()
        if item is None:
            continue
        role = item.get_role_name()
        name = item.get_name()
        if not name:
            interface = item.get_text_iface()
            if interface:
                end = min(130, atspi.Text.get_character_count(interface))
                name = atspi.Text.get_text(interface, 0, end)
        if name:
            labels.append((role, name[:130]))
        pending.extend(item.get_child_at_index(index) for index in reversed(range(item.get_child_count())))
    return labels


def exercise(application, control, atspi, type_text, read_text, wait, db_path, target, reference):
    expected = reference['files']
    names = set(reference['origin_names'])
    first, *remaining = expected
    source = control('Paste a link or drag it here', atspi.Role.ENTRY, scroll=True)

    def activate(name, role):
        if not control(name, role, scroll=True, sensitive=True).get_action_iface().do_action(0):
            raise RuntimeError(f'Could not activate {name}')

    def review(url):
        type_text(source, url)
        wait(lambda: read_text(atspi, source) == url, 5, 'public page link in the shared URL field')
        activate('Review', atspi.Role.PUSH_BUTTON)

    refusal = reference.get('refusal')
    if refusal:
        review(refusal['url'])
        message = f"The server returned HTTP {refusal['status']} while reviewing the link."

        def refused_labels():
            labels = review_diagnostic(application, atspi)
            return labels if any(message in name for _, name in labels) else None

        try:
            labels = wait(refused_labels, 12, 'visible server refusal')
        except RuntimeError as error:
            error.add_note(f'Installed refusal controls: {review_diagnostic(application, atspi)}')
            raise
        if any(role == 'dialog' for role, _ in labels):
            raise RuntimeError('A refused page review opened a download dialog')
    review(reference['page'])
    try:
        control(first, atspi.Role.CHECK_BOX, scroll=True)
    except RuntimeError as error:
        error.add_note(f'Installed review controls: {review_diagnostic(application, atspi)}')
        raise
    if (found := checkboxes(application, atspi)) != names:
        raise RuntimeError(f'Installed gallery differs from the public HTML references: {sorted(found)}')

    activate(first, atspi.Role.CHECK_BOX)
    activate('Audio', atspi.Role.TOGGLE_BUTTON)
    wait(lambda: not names.intersection(checkboxes(application, atspi)), 10, 'audio filter hides image entries')
    activate('Images', atspi.Role.TOGGLE_BUTTON)
    chosen = control(first, atspi.Role.CHECK_BOX, scroll=True)
    if not chosen.get_state_set().contains(atspi.StateType.CHECKED):
        raise RuntimeError('The image selection was lost after changing filters')
    for name in remaining:
        activate(name, atspi.Role.CHECK_BOX)
    activate('Choose destination', atspi.Role.PUSH_BUTTON)
    destination = control('Destination folder', atspi.Role.ENTRY, scroll=True)
    type_text(destination, target)
    wait(lambda: read_text(atspi, destination) == target, 5, 'chosen gallery destination')
    activate('Download', atspi.Role.PUSH_BUTTON)
    result = wait(lambda: completed(db_path, target, expected), 45, 'selected public images')
    return result | {'source': reference['page'], 'gallery_items': sorted(found), 'selection_preserved_after_filter': True,
                     'visible_refusal_without_dialog': refusal['status'] if refusal else None}
