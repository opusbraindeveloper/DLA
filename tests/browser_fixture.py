"""Isolated real API/engine fixture for the browser test; no Google or user data."""
import json
import os
import tempfile
import threading
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from drive_downloader.engine import Engine
from drive_downloader.providers import ProviderRegistry
from drive_downloader.http_transport import PinnedHTTPClient
from drive_downloader.server import LocalServer
from test_engine import TransferServer, FakeProvider, ROOT_ID, entry, PAYLOAD

with tempfile.TemporaryDirectory() as directory:
    base = Path(directory)
    downloads = base/'downloads'; downloads.mkdir()
    github_source = None
    if os.environ.get('DLA_GITHUB_FIXTURE') == '1':
        from tests.github_fixture import GitHubFixtureServer, GitHubFixtureClient, SOURCE
        transfer = GitHubFixtureServer()
        github_source = SOURCE
        http_client = GitHubFixtureClient(transfer)
    else:
        transfer = TransferServer()
        http_client = PinnedHTTPClient(allow_private=True, allowed_ports=(transfer.server_port,))
    transfer_thread = threading.Thread(target=transfer.serve_forever, daemon=True); transfer_thread.start()

    class Provider(FakeProvider):
        def parse(self, source):
            if not source.startswith('fixture_'):
                raise ValueError('Origen no reconocido por el fixture')
            return super().parse(source)

        def list_folder(self, folder_id, resource_key=None):
            if folder_id != ROOT_ID:
                while not (base/'release').exists() and not (base/'stop').exists():
                    time.sleep(.02)
            entries = ([entry(name='shot_014.1001.exr'), dict(id='nested_123456789012',name='frames',kind='folder')]
                       if folder_id == ROOT_ID else [entry('late_12345678901234567890','shot_014.1002.exr')])
            if os.environ.get('DLA_TREE_FIXTURE') == '1' and folder_id == ROOT_ID:
                entries += [entry(f'extra_{n:024}', f'extra-{n:04}.txt') for n in range(205)]
            return {'name':'Fixture','entries':entries,'complete':True,'warning':'Datos de prueba locales; no se consulta Google.'}

    registry = ProviderRegistry(drive=Provider(transfer, []), http_client=http_client)
    engine = Engine(base/'state.db', registry)
    # Existing Spanish flows explicitly request Spanish; fresh-default probes opt out.
    if os.environ.get('DLA_ENGLISH_DEFAULT_FIXTURE') != '1':
        engine.save_preferences({'locale': 'es'})
    engine.start()
    api = LocalServer(0, engine, 'browser-test-token')
    thread = threading.Thread(target=api.serve_forever, daemon=True); thread.start()

    def selector(*args, **kwargs):
        assert args[0][0] == 'zenity'
        (base/'picker-called').write_text('yes')
        return SimpleNamespace(returncode=0, stdout=str(downloads)+'\n')

    try:
        with patch('drive_downloader.server.subprocess.run', side_effect=selector):
            print(json.dumps({'origin':api.expected_origin,'token':api.token,'base':str(base),'destination':str(downloads), 'batchSources':[f'http://127.0.0.1:{transfer.server_port}/file?id=batch{i}' for i in range(2)], 'githubSource':github_source, 'payloadHash':__import__('hashlib').sha256(PAYLOAD).hexdigest()}),flush=True)
            while not (base/'stop').exists():
                time.sleep(.1)
    finally:
        (base/'release').touch()
        api.shutdown(); api.server_close(); engine.close()
        transfer.shutdown(); transfer.server_close()
