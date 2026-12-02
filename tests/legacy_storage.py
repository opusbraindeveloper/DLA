"""Load the historical readers used by schema compatibility tests."""
from pathlib import Path
from zipfile import ZipFile


def legacy_storage_source(revision):
    fixture = Path(__file__).with_name('fixtures') / 'legacy-storage.zip'
    with ZipFile(fixture) as archive:
        return archive.read(revision + '.py').decode('utf-8')
