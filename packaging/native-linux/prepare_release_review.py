"""Assemble or check a local DLA release review directory."""
import argparse
import hashlib
import json
from pathlib import Path, PurePosixPath
import re
import shutil
import subprocess
import sys
import tarfile
from tempfile import TemporaryDirectory

from compare_candidates import candidate
from package_layout import LEGACY_PACKAGE, PACKAGE
from verify_candidate import sha256


DOCS = (
    'docs/testing/release-requirements.md',
    'docs/providers/compatibility.md',
    'docs/release/recovery-rollback.md',
    'docs/release/candidate-content-review.md',
    'docs/testing/linux-candidate-verification.md',
)
INSTALLED_REVIEW_DOCS = ('docs/providers/media.md', 'docs/release/private-review.md')
WEBSITE = ('website/src', 'website/build.py', 'drive_downloader/static/brand.svg')
MANIFEST = 'review-manifest.json'
REBUILD_RECEIPT = 'rebuild-comparison.json'
PYTHON_SOURCES = 'python-sources.tar'
SOURCE_AUDIT = 'python-source-audit.json'
BROWSER_RECEIPT = 'browser-evidence.json'
DYNAMIC_TRIAL = 'browser-trial'
DYNAMIC_ARCHIVE = 'navegador-linux-x86-64.tar.gz'
DYNAMIC_INVENTORY = 'inventario-navegador.json'
DYNAMIC_EVIDENCE = 'wayland-evidence.json'
INSTALLED_BROWSER_DIR = 'browser-debian'
DYNAMIC_NOTICES = {
    'chromium/LICENSE.headless_shell', 'playwright/LICENSE', 'playwright/NOTICE',
    'playwright/node_modules/playwright-core/LICENSE', 'playwright/node_modules/playwright-core/NOTICE',
    'licenses/node-LICENSE.txt', 'licenses/nss-copyright.txt', 'licenses/nspr-copyright.txt',
}


def inventory(root):
    files = {}
    for path in sorted(root.rglob('*')):
        if path.is_symlink() or not (path.is_file() or path.is_dir()):
            raise ValueError('Review contains a symlink or special file')
        name = path.relative_to(root).as_posix()
        if path.is_file() and name != MANIFEST:
            files[name] = {'bytes': path.stat().st_size, 'sha256': sha256(path)}
    return files


def evidence_paths(names):
    if (not isinstance(names, list) or any(
            not isinstance(name, str) or
            not re.fullmatch(r'research/(accessibility|media)/[a-z0-9][a-z0-9.-]*\.json', name)
            for name in names)):
        raise ValueError('Installed evidence must be a list of research receipt paths')
    if len(names) != len(set(names)):
        raise ValueError('Installed evidence contains duplicate paths')
    return sorted(names)


def verify_installed_evidence(root, names, identity, package_hash):
    for name in evidence_paths(names):
        path = root / name
        if path.is_symlink() or not path.is_file():
            raise ValueError(f'Missing regular installed evidence: {name}')
        receipt = json.loads(path.read_text())
        if not isinstance(receipt, dict):
            raise ValueError(f'Invalid installed evidence: {name}')
        recorded = receipt.get('installed_wayland', receipt.get('corrected', receipt))
        hashes = receipt.get('evidence_sha256')
        serial_hash = receipt.get('serial_log_sha256') or (
            hashes.get('successful_serial_log') if isinstance(hashes, dict) else None)
        if (not isinstance(recorded, dict) or recorded.get('dla_version') != identity['version']
                or recorded.get('dla_deb_sha256') != package_hash
                or not isinstance(serial_hash, str) or not re.fullmatch(r'[0-9a-f]{64}', serial_hash)
                or not re.fullmatch(r'[0-9a-f]{64}', recorded.get('dla_executable_sha256', ''))
                or type(recorded.get('installed_dla_payload_entries_verified')) is not int
                or recorded['installed_dla_payload_entries_verified'] <= 0):
            raise ValueError(f'Installed evidence does not identify the exact Debian candidate: {name}')


def installed_browser_name(lifecycle):
    browser = lifecycle['environment']['installed_browser_debian']
    if (not re.fullmatch(r'[0-9]+(?:\.[0-9]+)+-[0-9]+', browser['version'])
            or not re.fullmatch(r'[0-9a-f]{64}', browser['sha256'])
            or lifecycle['package_lifecycle'].get('browser_companion_installed_and_purged') is not True):
        raise ValueError('Installed browser Debian does not match the lifecycle receipt')
    return f"downloadanything-gallery_{browser['version']}_amd64.deb"


def verify_installed_browser(path, lifecycle):
    expected = lifecycle['environment']['installed_browser_debian']
    if (path.name != installed_browser_name(lifecycle) or path.is_symlink() or not path.is_file()
            or sha256(path) != expected['sha256']):
        raise ValueError('Installed browser Debian does not match the lifecycle receipt')


def verify_rebuild(receipt, identity, artifacts):
    comparison = receipt.get('comparison', receipt)
    if (comparison['candidate'] != identity or comparison['artifact_hashes_match'] is not True
            or comparison['artifacts'] != {name: {'left_sha256': digest, 'right_sha256': digest, 'match': True}
                                            for name, digest in artifacts.items()}):
        raise ValueError('Rebuild comparison does not identify the exact private candidate artifacts')


def verify_python_sources(archive, receipt, identity, artifacts):
    if (not isinstance(receipt, dict) or receipt.get('candidate') != identity
            or receipt.get('artifacts') != artifacts or receipt.get('published') is not False
            or receipt.get('license_clearance') is not False
            or receipt.get('private_python_source_companion_sha256') != sha256(archive)):
        raise ValueError('Python source audit does not match the candidate and companion')
    sources = receipt.get('python_sources')
    if not isinstance(sources, dict) or not sources or receipt.get('python_source_archives_verified') != len(sources):
        raise ValueError('Python source audit has an invalid distribution inventory')
    expected = {}
    for row in sources.values():
        if (not isinstance(row, dict) or not re.fullmatch(r'[A-Za-z0-9_.+-]+\.tar\.gz', row.get('filename', ''))
                or type(row.get('bytes')) is not int or row['bytes'] <= 0
                or not re.fullmatch(r'[a-f0-9]{64}', row.get('sha256', ''))):
            raise ValueError('Invalid archive in the Python source audit')
        expected['sources/' + row['filename']] = row
    with tarfile.open(archive, 'r:') as bundle:
        members = bundle.getmembers()
        if (len(expected) != len(sources) or len(members) != len(expected) + 1
                or {item.name for item in members} != {*expected, 'source-audit.json'}
                or any(not item.isfile() for item in members)):
            raise ValueError('Python source companion has unexpected members')
        with bundle.extractfile('source-audit.json') as stream:
            embedded = json.load(stream)
        if (not isinstance(embedded, dict) or any(receipt.get(key) != value for key, value in embedded.items())
                or any(embedded.get(key) != receipt[key] for key in ('candidate', 'artifacts', 'python_sources'))):
            raise ValueError('Embedded Python source audit differs from its verified receipt')
        for name, row in expected.items():
            with bundle.extractfile(name) as stream:
                if bundle.getmember(name).size != row['bytes'] or hashlib.file_digest(stream, 'sha256').hexdigest() != row['sha256']:
                    raise ValueError(f'Python source companion member differs from its verified bytes: {name}')


def verify_browser_evidence(receipt, identity, artifacts):
    if (not isinstance(receipt, dict) or receipt.get('candidate') != identity['version']
            or receipt.get('application_source_commit') != identity['source_commit']
            or receipt.get('application_source_archive_sha256') != artifacts['application_source']
            or receipt.get('matched_debian_sha256') != artifacts['debian_package']
            or receipt.get('installed_desktop_executed') is not False
            or receipt.get('tcp_loopback_exercised') is not True
            or not re.fullmatch(r'[0-9a-f]{64}', receipt.get('serial_log_sha256', ''))):
        raise ValueError('Browser evidence does not identify the exact candidate source and Debian')


def verify_dynamic_trial(root, identity, package_hash):
    deb_name = f"{PACKAGE}_{identity['version']}_amd64.deb"
    if sha256(root / deb_name) != package_hash:
        raise ValueError('Dynamic trial Debian differs from the candidate')
    archive = root / DYNAMIC_ARCHIVE
    runtime_hash = sha256(archive)
    record_path = root / DYNAMIC_INVENTORY
    record = json.loads(record_path.read_text())
    receipt = json.loads((root / DYNAMIC_EVIDENCE).read_text())
    native = receipt['native_install']
    if (record['runtime_sha256'] != runtime_hash or receipt['runtime_sha256'] != runtime_hash
            or sha256(record_path) != receipt['per_file_inventory_sha256']
            or sha256(root / 'probar.sh') != receipt['launcher_sha256']
            or receipt['debian_package_unchanged_from_integration69'] is not True
            or receipt['published'] is not False
            or native['dla_version'] != identity['version'] or native['dla_deb_sha256'] != package_hash
            or native['gdk_backend'] != 'wayland' or native['sandboxed_renderer_on_both_launches'] is not True
            or native['public_gallery']['library_entry_and_bytes_restored'] is not True
            or receipt['browser_matches_playwright_browsers_json'] is not True
            or any(record[key] != receipt[key] for key in ('browser', 'playwright', 'node'))):
        raise ValueError('Dynamic trial does not match its installed Wayland evidence')
    if (root / 'SHA256SUMS').read_text() != f'{package_hash}  {deb_name}\n{runtime_hash}  {DYNAMIC_ARCHIVE}\n':
        raise ValueError('Dynamic trial launcher checksums differ')
    expected = record['files']
    if not DYNAMIC_NOTICES <= expected.keys() or len(expected) != receipt['runtime_files_sha256_checked']:
        raise ValueError('Invalid dynamic browser file inventory')
    actual = {}
    with tarfile.open(archive, 'r|gz') as bundle:
        for member in bundle:
            path = PurePosixPath(member.name)
            if (not member.isfile() or path.is_absolute() or '..' in path.parts
                    or member.name != path.as_posix() or member.name in actual or member.name not in expected):
                raise ValueError('Unexpected dynamic browser archive member')
            with bundle.extractfile(member) as stream:
                actual[member.name] = {'bytes': member.size, 'sha256': hashlib.file_digest(stream, 'sha256').hexdigest()}
    if actual != expected:
        raise ValueError('Dynamic browser files differ from the verified inventory')


def verify(root, manifest_sha256=None):
    manifest = root / MANIFEST
    if manifest.is_symlink() or not manifest.is_file():
        raise ValueError('Missing regular review manifest')
    if manifest_sha256 is not None and sha256(manifest) != manifest_sha256:
        raise ValueError('Review manifest does not match the expected SHA-256')
    expected = json.loads(manifest.read_text())
    if expected['schema_version'] != 1 or expected['published'] is not False:
        raise ValueError('Unsupported review manifest')
    if expected['files'] != inventory(root):
        raise ValueError('Review files differ from the manifest')
    identity, artifacts = candidate(root / 'candidate')
    if identity != expected['candidate'] or artifacts != expected['candidate_artifacts']:
        raise ValueError('Candidate does not match the review identity')
    lifecycle = json.loads((root / 'dpkg-lifecycle.json').read_text())
    verify_lifecycle(lifecycle, identity, artifacts['debian_package'])
    verify_installed_evidence(root, expected.get('installed_evidence', []), identity, artifacts['debian_package'])
    if expected.get('rebuild_evidence') is True:
        verify_rebuild(json.loads((root / REBUILD_RECEIPT).read_text()), identity, artifacts)
    if expected.get('python_source_companion') is True:
        verify_python_sources(root / PYTHON_SOURCES, json.loads((root / SOURCE_AUDIT).read_text()), identity, artifacts)
    if expected.get('browser_evidence') is True:
        verify_browser_evidence(json.loads((root / BROWSER_RECEIPT).read_text()), identity, artifacts)
    if expected.get('dynamic_browser_trial') is True:
        verify_dynamic_trial(root / DYNAMIC_TRIAL, identity, artifacts['debian_package'])
    if expected.get('installed_browser_debian') is True:
        verify_installed_browser(root / INSTALLED_BROWSER_DIR / installed_browser_name(lifecycle), lifecycle)
    return expected


def verify_lifecycle(lifecycle, identity, package_hash):
    if 'package_lifecycle' in lifecycle:
        return verify_gallery_lifecycle(lifecycle, identity, package_hash)
    transitions = lifecycle['transitions']
    operations = [step['operation'] for step in transitions]
    if lifecycle.get('dependencies_enforced') is True:
        if operations != ['install', 'upgrade', 'purge']:
            raise ValueError('Installed lifecycle evidence must cover install, upgrade and purge')
        install, upgrade, purge = transitions
        fixtures = lifecycle['fixtures']
        environment = lifecycle['environment']
        if (upgrade['version'] != identity['version'] or upgrade['deb_sha256'] != package_hash
                or not re.fullmatch(r'[0-9a-f]{64}', install['deb_sha256'])
                or install['deb_sha256'] == package_hash or install['version'] == identity['version']
                or any(step['installed_cli_help_passed'] is not True for step in (install, upgrade))
                or purge['package_unregistered'] is not True or purge['program_and_desktop_launcher_removed'] is not True
                or lifecycle['same_sqlite_and_download_fixture_bytes_after_upgrade_and_purge'] is not True
                or lifecycle['native_download_in_this_trial'] is not False
                or any(not re.fullmatch(r'[0-9a-f]{64}', fixtures[key])
                       for key in ('sqlite_fixture_sha256', 'download_fixture_sha256'))
                or not re.fullmatch(r'[0-9a-f]{64}', lifecycle['serial_log_sha256'])
                or any(not isinstance(environment[key], str) or not environment[key].strip()
                       for key in ('distribution', 'kernel', 'virtualization', 'filesystem'))):
            raise ValueError('Installed lifecycle evidence does not match the candidate and its test scope')
        return ('El recibo `dpkg-lifecycle.json` cubre instalación, actualización y purga\n'
                'con comprobación de dependencias. Verifica la conservación de dos archivos\n'
                'de prueba, una base SQLite y una descarga preexistente.\n')
    if operations == ['install_legacy', 'replace_legacy', 'purge_new_for_rollback', 'rollback_to_legacy', 'purge_legacy']:
        install, replacement, purge, rollback, final = transitions
        expected_fields = {'Package': PACKAGE, 'Conflicts': LEGACY_PACKAGE, 'Replaces': LEGACY_PACKAGE}
        if (identity.get('package_name') != PACKAGE
                or lifecycle['package_fields'] != expected_fields
                or [step['package'] for step in transitions] != [
                    LEGACY_PACKAGE, PACKAGE, PACKAGE, LEGACY_PACKAGE, LEGACY_PACKAGE]
                or replacement['version'] != identity['version']
                or replacement['artifact_sha256'] != package_hash
                or (install['version'], install['artifact_sha256']) !=
                   (rollback['version'], rollback['artifact_sha256'])
                or any(step['frozen_cli_help_and_source_sqlite_backup_verified'] is not True
                       for step in (install, replacement, rollback))
                or any(step['package_files_removed'] is not True for step in (purge, final))
                or any(step['existing_data_preserved'] is not True for step in transitions)
                or any(not re.fullmatch(r'[0-9a-f]{64}', lifecycle[key])
                       for key in ('existing_sqlite_sha256', 'existing_download_sha256'))
                or lifecycle['dependencies_enforced'] is not False
                or lifecycle['temporary_root_removed'] is not True):
            raise ValueError('Debian migration evidence does not match the candidate and its test scope')
        return ('El recibo `dpkg-lifecycle.json` cubre el reemplazo del paquete anterior y\n'
                'la reversión en una raíz temporal con las dependencias desactivadas.\n')
    if ([step['operation'] for step in transitions] != ['install', 'upgrade', 'purge']
            or transitions[1]['version'] != identity['version']
            or transitions[1]['artifact_sha256'] != package_hash
            or not transitions[1]['installed_cli_help_passed']
            or not transitions[2]['package_files_removed']
            or len({step['existing_download_sha256'] for step in transitions}) != 1
            or lifecycle['dependencies_required_for_install']
            or lifecycle['fresh_download_from_native_window']):
        raise ValueError('Lifecycle evidence does not match the candidate and its test scope')
    return ('El recibo `dpkg-lifecycle.json` cubre instalación, actualización y purga\n'
            'en una raíz temporal con las dependencias desactivadas.\n')


def verify_gallery_lifecycle(receipt, identity, package_hash):
    state = receipt['state']
    files = state['files']
    environment = receipt['environment']
    verified = ('clean_install_of_previous_candidate', 'upgrade_preserved_database_and_files_byte_for_byte',
                'upgraded_library_reopened_offline', 'candidate_purged',
                'purge_preserved_database_and_files_byte_for_byte')

    def digest(value):
        return isinstance(value, str) and re.fullmatch(r'[0-9a-f]{64}', value)

    if (receipt.get('version') != identity['version'] or receipt.get('source_commit') != identity['source_commit']
            or receipt.get('package_sha256') != package_hash or receipt.get('published') is not False
            or not receipt.get('from_version') or receipt['from_version'] == identity['version']
            or not digest(receipt.get('from_package_sha256')) or receipt['from_package_sha256'] == package_hash
            or not digest(receipt.get('serial_log_sha256'))
            or not digest(state.get('database_sha256_at_purge')) or state.get('database_integrity') != 'ok'
            or type(state.get('gallery_jobs')) is not int or state['gallery_jobs'] != 1
            or not isinstance(files, dict) or not files
            or any(not isinstance(row, dict) or type(row.get('bytes')) is not int or row['bytes'] <= 0
                   or not digest(row.get('sha256')) for row in files.values())
            or environment.get('gdk_backend') != 'wayland' or environment.get('network_link_down_during_upgrade_and_purge') is not True
            or any(receipt['package_lifecycle'].get(step) is not True for step in verified)):
        raise ValueError('Gallery lifecycle evidence does not match the candidate and its test scope')
    if {'database_index_upgrade', 'indexed_library_rollback'} <= receipt.keys():
        raise ValueError('Conflicting library rollback evidence')
    if 'database_index_upgrade' in receipt:
        migration = receipt['database_index_upgrade']
        before = migration['before']
        after = migration['after']
        if (migration['pre_index_backup_verified'] is not True
                or migration['rollback_version'] != receipt['from_version']
                or migration['rollback_package_sha256'] != receipt['from_package_sha256']
                or not digest(before['logical_sha256']) or before['files'] != len(files)
                or before['files_tree_live_present'] is not False
                or after != (before | {'files_tree_live_present': True})
                or migration['after_rollback'] != after):
            raise ValueError('Database index rollback evidence differs from the original library')
        return ('El recibo `dpkg-lifecycle.json` cubre la actualización, la vuelta al Debian anterior\n'
                'y la desinstalación en Ubuntu. Verifica las descargas y el contenido de SQLite\n'
                'antes y después de crear el índice, incluida la reapertura de Biblioteca sin red.\n')
    if 'indexed_library_rollback' in receipt:
        rollback = receipt['indexed_library_rollback']
        before = rollback['before']
        if (rollback['backup_verified'] is not True
                or rollback['library_reopened_offline'] is not True
                or rollback['version'] != receipt['from_version']
                or rollback['package_sha256'] != receipt['from_package_sha256']
                or before['files_tree_live_present'] is not True
                or not digest(before['logical_sha256']) or before['files'] != len(files)
                or rollback['after_upgrade'] != before or rollback['after_rollback'] != before):
            raise ValueError('Indexed library differs after upgrade or rollback')
        return ('El recibo de ciclo de vida cubre la actualización, la reversión y la purga en Ubuntu.\n'
                'Las descargas y la biblioteca indexada se conservaron durante la prueba.\n')
    return ('El recibo `dpkg-lifecycle.json` cubre la actualización y la desinstalación\n'
            'en Ubuntu. Verifica los hashes de la base SQLite y de los archivos de una\n'
            'galería pública que la versión anterior descargó desde la ventana.\n')


def prepare(args):
    output = args.output.absolute()
    if output.exists() or output.is_symlink():
        raise ValueError('Choose a new review directory')
    source = args.candidate.resolve(strict=True)
    identity, artifacts = candidate(source)
    git = ['git', '--no-replace-objects', '-C', args.repo.resolve(strict=True)]
    review_commit = subprocess.check_output(
        [*git, 'rev-parse', '--verify', '--end-of-options', args.review_commit + '^{commit}'], text=True).strip()
    subprocess.run([*git, 'merge-base', '--is-ancestor', identity['source_commit'], review_commit], check=True)
    tree = subprocess.check_output(
        [*git, 'rev-parse', identity['source_commit'] + '^{tree}'], text=True).strip()
    if tree != identity['source_tree']:
        raise ValueError('Candidate tree differs from Git')
    lifecycle = json.loads(args.lifecycle.read_text())
    lifecycle_summary = verify_lifecycle(lifecycle, identity, artifacts['debian_package'])
    evidence = evidence_paths(getattr(args, 'installed_evidence', []))
    documents = DOCS + INSTALLED_REVIEW_DOCS if evidence else DOCS
    rebuild_path = getattr(args, 'rebuild_evidence', None)
    rebuild_receipt = rebuild_path.read_bytes() if rebuild_path else None
    if rebuild_receipt is not None:
        verify_rebuild(json.loads(rebuild_receipt), identity, artifacts)
    if (args.python_sources is None) != (args.source_audit is None):
        raise ValueError('Supply both the Python source companion and its audit receipt')
    dynamic_trial = getattr(args, 'dynamic_browser_trial', None)
    dynamic_evidence = getattr(args, 'dynamic_browser_evidence', None)
    if (dynamic_trial is None) != (dynamic_evidence is None):
        raise ValueError('Supply both the dynamic browser trial and its installed evidence')
    browser_deb = getattr(args, 'installed_browser_deb', None)
    if browser_deb is not None:
        verify_installed_browser(browser_deb, lifecycle)

    with TemporaryDirectory(prefix='.dla-review-', dir=output.parent) as temporary:
        work = Path(temporary)
        stage = work / 'review'
        stage.mkdir(mode=0o700)
        result = stage / 'candidate'
        receipt = json.loads((source / 'candidate-verified.json').read_text())
        for name in ('candidate-verified.json', 'source.tar', 'source-manifest.json',
                     'build-a/notices/sbom.cdx.json', receipt['package'], receipt['component_source_companion']):
            target = result / name
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(source / name, target)
        shutil.copyfile(args.lifecycle, stage / 'dpkg-lifecycle.json')
        if rebuild_receipt is not None:
            (stage / REBUILD_RECEIPT).write_bytes(rebuild_receipt)
        if args.python_sources is not None:
            shutil.copyfile(args.python_sources, stage / PYTHON_SOURCES)
            shutil.copyfile(args.source_audit, stage / SOURCE_AUDIT)
        if args.browser_evidence is not None:
            shutil.copyfile(args.browser_evidence, stage / BROWSER_RECEIPT)
        if dynamic_trial is not None:
            browser = stage / DYNAMIC_TRIAL
            browser.mkdir()
            for name in ('README.md', 'probar.sh', 'SHA256SUMS', DYNAMIC_ARCHIVE, DYNAMIC_INVENTORY):
                shutil.copyfile(dynamic_trial / name, browser / name)
            (browser / Path(receipt['package']).name).hardlink_to(result / receipt['package'])
            shutil.copyfile(dynamic_evidence, browser / DYNAMIC_EVIDENCE)
        if browser_deb is not None:
            installed = stage / INSTALLED_BROWSER_DIR
            installed.mkdir()
            shutil.copyfile(browser_deb, installed / browser_deb.name)

        archive = work / 'review-source.tar'
        snapshot = work / 'snapshot'
        snapshot.mkdir()
        subprocess.run([*git, 'archive', '--format=tar', '--output', archive, review_commit, '--',
                        *WEBSITE, *documents, *evidence], check=True)
        with tarfile.open(archive) as files:
            files.extractall(snapshot, filter='data')
        verify_installed_evidence(snapshot, evidence, identity, artifacts['debian_package'])
        for name in evidence:
            target = stage / name
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(snapshot / name, target)
        subprocess.run([sys.executable, '-B', snapshot / 'website/build.py'],
                       check=True, capture_output=True)
        shutil.copytree(snapshot / 'website/dist', stage / 'website')
        for name in documents:
            target = stage / 'docs' / Path(name).name
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(snapshot / name, target)
        evidence_index = ''
        if evidence:
            evidence_index = '\n## Pruebas del Debian instalado\n\n' + ''.join(
                f'- [{Path(name).stem}]({name})\n' for name in evidence)
        rebuild_link = ''
        if rebuild_receipt is not None:
            rebuild_link = f'La [comparación de las compilaciones]({REBUILD_RECEIPT}) documenta el entorno y los hashes.\n'
        supplementary_links = ''
        if args.python_sources is not None:
            supplementary_links += (f'El [complemento de fuentes de Python]({PYTHON_SOURCES}) incluye su '
                                    f'[recibo de auditoría]({SOURCE_AUDIT}).\n')
        if args.browser_evidence is not None:
            supplementary_links += f'Las [pruebas de navegador]({BROWSER_RECEIPT}) usan el servidor del código fuente del candidato.\n'
        if dynamic_trial is not None:
            supplementary_links += (f'La [prueba con navegador dinámico]({DYNAMIC_TRIAL}/README.md) acompaña el mismo Debian '
                                    f'y el [recibo de Wayland]({DYNAMIC_TRIAL}/{DYNAMIC_EVIDENCE}).\n')
        if browser_deb is not None:
            supplementary_links += (f'El [Debian auxiliar del navegador]({INSTALLED_BROWSER_DIR}/{browser_deb.name}) '
                                    f'se instala junto al Debian principal.\n')
        (stage / 'README.md').write_text(
            f"# Revisión privada de DLA\n\nCandidato Linux `{identity['version']}` para x86-64.\n\n"
            f"[Instalador Debian](candidate/{receipt['package']})\n\n"
            "El directorio `candidate` conserva el código fuente, las fuentes de\n"
            "componentes, el SBOM y el recibo de la compilación. El paquete contiene sus avisos.\n"
            "El sitio bilingüe se abre desde [website/index.html](website/index.html).\n"
            "Los documentos proceden del commit de revisión indicado en el manifiesto.\n"
            "Sus enlaces cruzados se resuelven en el repositorio de ese commit.\n\n"
            f"{lifecycle_summary}Consulta los requisitos pendientes y el\n"
            "procedimiento de recuperación en `docs`. La publicación y el despliegue\n"
            "requieren aprobación expresa.\n" + rebuild_link + supplementary_links + evidence_index, encoding='utf-8')
        manifest = {'schema_version': 1, 'candidate': identity, 'candidate_artifacts': artifacts,
                    'review_source_commit': review_commit, 'files': inventory(stage), 'published': False}
        if evidence:
            manifest['installed_evidence'] = evidence
        if rebuild_receipt is not None:
            manifest['rebuild_evidence'] = True
        if args.python_sources is not None:
            manifest['python_source_companion'] = True
        if args.browser_evidence is not None:
            manifest['browser_evidence'] = True
        if dynamic_trial is not None:
            manifest['dynamic_browser_trial'] = True
        if browser_deb is not None:
            manifest['installed_browser_debian'] = True
        (stage / MANIFEST).write_text(json.dumps(manifest, indent=2) + '\n', encoding='utf-8')
        verify(stage)
        stage.rename(output)
    return manifest


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    actions = parser.add_subparsers(dest='action', required=True)
    build = actions.add_parser('prepare')
    for name in ('candidate', 'repo', 'output', 'lifecycle'):
        build.add_argument('--' + name, type=Path, required=True)
    build.add_argument('--review-commit', required=True)
    build.add_argument('--rebuild-evidence', type=Path,
                       help='Verified build comparison matching all candidate artifacts')
    build.add_argument('--installed-evidence', action='append', default=[], metavar='RECEIPT',
                       help='Git path of a tested installed receipt for the same Debian; repeat to include more')
    build.add_argument('--python-sources', type=Path, help='Private Python source archive')
    build.add_argument('--source-audit', type=Path, help='Audit receipt identifying the Python archive and candidate')
    build.add_argument('--browser-evidence', type=Path, help='Browser receipt for the exact candidate source CLI')
    build.add_argument('--dynamic-browser-trial', type=Path, help='Private launch directory including the browser runtime')
    build.add_argument('--dynamic-browser-evidence', type=Path, help='Exact installed Wayland receipt for the dynamic trial')
    build.add_argument('--installed-browser-deb', type=Path, help='Browser Debian verified during the exact lifecycle')
    check = actions.add_parser('verify')
    check.add_argument('directory', type=Path)
    check.add_argument('--manifest-sha256')
    args = parser.parse_args()
    try:
        if args.action == 'prepare':
            result = prepare(args)
            reviewed = args.output
        else:
            reviewed = args.directory.resolve(strict=True)
            result = verify(reviewed, args.manifest_sha256)
    except (OSError, ValueError, KeyError, TypeError, subprocess.CalledProcessError, tarfile.TarError) as error:
        parser.exit(1, f'{error}\n')
    print(json.dumps({'version': result['candidate']['version'],
                      'review_source_commit': result['review_source_commit'],
                      'files_verified': len(result['files']),
                      'manifest_sha256': sha256(reviewed / MANIFEST)}))


if __name__ == '__main__':
    main()
