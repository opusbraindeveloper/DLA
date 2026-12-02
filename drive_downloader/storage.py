"""SQLite state and descriptor-relative, non-overwriting filesystem operations."""
import contextlib
import ctypes
import errno
import os
import re
import sqlite3
import stat
import sys
import threading
import time
import unicodedata
from pathlib import Path
from .diagnostics import install as install_diagnostics
from .errors import DestinationUnavailable
from .windows_storage import WindowsDestination, is_windows_device


def publish_noreplace(parent, part, final, *, source_parent=None):
    """Publish two descriptor-relative names without replacing the destination.

    Return whether rename consumed the temporary name. Filesystems without an
    exclusive rename can use the hard-link path.
    """
    if any(not isinstance(name, str) or not name or name in ('.', '..')
           or any(separator in name for separator in ('/', '\\', '\0')) for name in (part, final)):
        raise ValueError('Cada nombre de publicación debe ser un componente de ruta')
    if source_parent is None:
        source_parent = parent
    libc = ctypes.CDLL(None, use_errno=True)
    if sys.platform == 'darwin':
        symbol, exclusive = 'renameatx_np', 0x00000004  # RENAME_EXCL
    else:
        symbol, exclusive = 'renameat2', 1  # RENAME_NOREPLACE
    rename = getattr(libc, symbol, None)
    if rename is not None:
        rename.argtypes = [ctypes.c_int, ctypes.c_char_p, ctypes.c_int,
                           ctypes.c_char_p, ctypes.c_uint]
        rename.restype = ctypes.c_int
        if rename(source_parent, os.fsencode(part), parent, os.fsencode(final), exclusive) == 0:
            return True
        code = ctypes.get_errno()
        if code not in (errno.ENOSYS, errno.EINVAL, errno.ENOTSUP, errno.EOPNOTSUPP):
            raise OSError(code, os.strerror(code), final)
    os.link(part, final, src_dir_fd=source_parent, dst_dir_fd=parent, follow_symlinks=False)
    return False


SCHEMA = """
CREATE TABLE IF NOT EXISTS jobs (
 id TEXT PRIMARY KEY, source TEXT NOT NULL, name TEXT NOT NULL, destination TEXT NOT NULL,
 device INTEGER NOT NULL, inode INTEGER NOT NULL, state TEXT NOT NULL,
 concurrency INTEGER NOT NULL, index_complete INTEGER NOT NULL DEFAULT 0,
 error TEXT, warning TEXT, created REAL NOT NULL);
CREATE TABLE IF NOT EXISTS folders (
 job_id TEXT NOT NULL, source_id TEXT NOT NULL, path TEXT NOT NULL,
 resource_key TEXT, state TEXT NOT NULL DEFAULT 'pending', error TEXT,
 PRIMARY KEY(job_id,source_id));
CREATE TABLE IF NOT EXISTS files (
 id INTEGER PRIMARY KEY, job_id TEXT NOT NULL, source_id TEXT NOT NULL,
 resource_key TEXT, path TEXT NOT NULL, path_key TEXT NOT NULL,
 size INTEGER, md5 TEXT, state TEXT NOT NULL DEFAULT 'pending',
 bytes INTEGER NOT NULL DEFAULT 0, etag TEXT, prefix_hash TEXT,
 local_hash TEXT, verification TEXT, error TEXT, attempts INTEGER NOT NULL DEFAULT 0,
 next_attempt REAL NOT NULL DEFAULT 0, UNIQUE(job_id,path_key));
CREATE INDEX IF NOT EXISTS files_queue ON files(state,next_attempt,job_id,id);
CREATE INDEX IF NOT EXISTS files_job ON files(job_id,state,id);
CREATE TABLE IF NOT EXISTS gallery_assets (
 job_id TEXT NOT NULL, source_id TEXT NOT NULL, url TEXT NOT NULL,
 name TEXT NOT NULL, ordinal INTEGER NOT NULL, PRIMARY KEY(job_id,source_id));
CREATE TABLE IF NOT EXISTS events (
 id INTEGER PRIMARY KEY, job_id TEXT, file_id INTEGER, time REAL NOT NULL,
 kind TEXT NOT NULL, message TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS batches (
 id TEXT PRIMARY KEY, name TEXT NOT NULL, destination TEXT NOT NULL,
 concurrency INTEGER NOT NULL, created REAL NOT NULL);
CREATE TABLE IF NOT EXISTS batch_items (
 batch_id TEXT NOT NULL, ordinal INTEGER NOT NULL, source TEXT NOT NULL,
 job_id TEXT, status TEXT NOT NULL, error TEXT, PRIMARY KEY(batch_id,ordinal));
CREATE TABLE IF NOT EXISTS job_policy (
 job_id TEXT PRIMARY KEY, priority INTEGER NOT NULL DEFAULT 0,
 last_scheduled REAL NOT NULL DEFAULT 0);
CREATE TABLE IF NOT EXISTS preferences (
 key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS selection_rules (
 job_id TEXT NOT NULL, path TEXT NOT NULL, selected INTEGER NOT NULL,
 PRIMARY KEY(job_id,path));
"""


class Database:
    def __init__(self, path):
        path = Path(path)
        if os.name == 'nt':
            path = path.absolute()
        self.path = path
        self._resources = contextlib.ExitStack()
        self.mutex = threading.RLock()
        try:
            if os.name == 'nt':
                self._lock_windows(path)
            else:
                self._lock_posix(path)
            self.conn = sqlite3.connect(path, check_same_thread=False, isolation_level=None)
            self._resources.callback(self.conn.close)
            if os.name != 'nt':
                os.chmod(path, 0o600)
            self._initialize(path)
        except BaseException:
            self.close()
            raise

    def _lock_posix(self, path):
        import fcntl

        path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        if path.is_symlink():
            raise ValueError('La base de datos no puede ser un enlace simbólico')
        lock_fd = os.open(str(path) + '.lock', os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
        self._resources.callback(os.close, lock_fd)
        try:
            fcntl.flock(lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            raise RuntimeError('Ya hay una instancia usando esta base de datos') from None

    def _lock_windows(self, path):
        # The application state directory inherits access controls from its parent.
        with WindowsDestination(path.anchor) as volume:
            relative = '/'.join(path.parts[1:])
            with volume.parent(relative, create=True):
                pass
        root = self._resources.enter_context(WindowsDestination(path.parent))
        with root.parent(path.name + '.lock', create=False) as (parent, lock_name):
            try:
                lock_fd = root.open_file(parent, lock_name, writable=True)
            except OSError as error:
                if getattr(error, 'winerror', None) in (32, 33):
                    raise RuntimeError('Ya hay una instancia usando esta base de datos') from None
                raise
            self._resources.callback(os.close, lock_fd)
            for suffix in ('', '-wal', '-shm', '-journal'):
                try:
                    existing = root.stat_file(parent, path.name + suffix)
                except FileNotFoundError:
                    continue
                if not stat.S_ISREG(existing.st_mode) or existing.st_nlink != 1:
                    raise ValueError('Archivo de estado no seguro')

    def _initialize(self, path):
        self.conn.row_factory = sqlite3.Row
        self.conn.execute('PRAGMA journal_mode=WAL')
        self.conn.execute('PRAGMA synchronous=FULL')
        version = self.conn.execute('PRAGMA user_version').fetchone()[0]
        # Schema 5 starts with media jobs, 6 with pairs, 7 with HLS inventory, 8 with segmented pairs, 9 with DASH inventory; not by
        # opening a database. Earlier engines must reject incompatible bindings.
        if version > 9:
            raise RuntimeError('Base de datos de una versión posterior')
        self.conn.executescript(SCHEMA)
        if version < 2:
            with self.transaction() as c:
                for table, columns in {
                    'jobs': [('revision', 'INTEGER NOT NULL DEFAULT 1'), ('last_indexed_at', 'REAL'),
                             ('last_verified_at', 'REAL'), ('name_custom', 'INTEGER NOT NULL DEFAULT 0')],
                    'folders': [('seen_revision', 'INTEGER NOT NULL DEFAULT 0'), ('path_key', 'TEXT')],
                    'files': [('source_parent', "TEXT NOT NULL DEFAULT ''"), ('source_name', 'TEXT'),
                              ('seen_revision', 'INTEGER NOT NULL DEFAULT 0'),
                              ('source_status', "TEXT NOT NULL DEFAULT 'unverified'"),
                              ('retired', 'INTEGER NOT NULL DEFAULT 0'), ('remote_modified', 'TEXT'),
                              ('checked_at', 'REAL'), ('check_error', 'TEXT')],
                }.items():
                    for name, definition in columns:
                        c.execute(f'ALTER TABLE {table} ADD COLUMN {name} {definition}')
                # Recover source-parent identity for v1 manifests without network calls.
                parents = {(r['job_id'], r['path']): r['source_id'] for r in c.execute('SELECT * FROM folders')}
                for row in c.execute('SELECT job_id,source_id,path FROM folders').fetchall():
                    c.execute('UPDATE folders SET path_key=?,seen_revision=1 WHERE job_id=? AND source_id=?',
                              (row['path'].casefold(), row['job_id'], row['source_id']))
                for row in c.execute('SELECT id,job_id,path FROM files').fetchall():
                    parent, _, name = row['path'].rpartition('/')
                    c.execute('UPDATE files SET source_parent=?,source_name=?,seen_revision=1 WHERE id=?',
                              (parents.get((row['job_id'], parent), ''), name, row['id']))
                c.execute('CREATE INDEX IF NOT EXISTS files_source ON files(job_id,source_id,source_parent,retired)')
                c.execute('CREATE INDEX IF NOT EXISTS folders_path ON folders(job_id,path_key)')
                c.execute('PRAGMA user_version=2')
        if version < 3:
            # Old schedulers do not honor selection. Version gate must fail closed;
            # retain a pre-selection snapshot for explicit rollback, never downgrade.
            if self.rows('SELECT id FROM jobs LIMIT 1'):
                self.backup(path.with_name(path.name + f'.pre-selection-v2-{time.time_ns()}.bak'))
            with self.transaction() as c:
                c.execute('ALTER TABLE files ADD COLUMN selected INTEGER NOT NULL DEFAULT 1')
                c.execute("UPDATE files SET selected=0 WHERE source_status='unsupported'")
                c.execute('CREATE INDEX IF NOT EXISTS files_selected_queue ON files(job_id,selected,state,retired,next_attempt)')
                c.execute('PRAGMA user_version=3')

        if version < 4:
            # Older engines cannot verify a provider's SHA-256 digest. Keep a
            # schema-3 rollback snapshot; never downgrade user_version in place.
            try:
                populated = self.rows('''SELECT 1 FROM jobs UNION ALL SELECT 1 FROM files
                    UNION ALL SELECT 1 FROM folders UNION ALL SELECT 1 FROM events
                    UNION ALL SELECT 1 FROM batches UNION ALL SELECT 1 FROM batch_items
                    UNION ALL SELECT 1 FROM job_policy UNION ALL SELECT 1 FROM preferences
                    UNION ALL SELECT 1 FROM selection_rules LIMIT 1''')
                if not populated:
                    optional_tables = self.rows("SELECT name FROM sqlite_master WHERE type='table' AND name IN ('recovery','diagnostic_records')")
                    populated = any(self.rows(f"SELECT 1 FROM {row['name']} LIMIT 1") for row in optional_tables)
                if populated:
                    self.backup(path.with_name(path.name + f'.pre-source-sha256-v3-{time.time_ns()}.bak'))
                with self.transaction() as c:
                    c.execute('''ALTER TABLE files ADD COLUMN source_sha256 TEXT
                        CHECK(source_sha256 IS NULL OR (
                            typeof(source_sha256)='text' AND length(source_sha256)=64
                            AND length(CAST(source_sha256 AS BLOB))=64
                            AND source_sha256 NOT GLOB '*[^0-9a-fA-F]*'))''')
                    c.execute('PRAGMA user_version=4')
            except BaseException:
                self.close()
                raise

        self.conn.execute("""CREATE INDEX IF NOT EXISTS files_tree_live
            ON files(job_id,path,source_status,selected,size,state)
            WHERE retired=0 AND source_status<>'missing'""")
        install_diagnostics(self.conn)

    @contextlib.contextmanager
    def transaction(self):
        with self.mutex:
            self.conn.execute('BEGIN IMMEDIATE')
            try:
                yield self.conn
                self.conn.execute('COMMIT')
            except BaseException:
                self.conn.execute('ROLLBACK')
                raise

    def rows(self, sql, args=()):
        with self.mutex:
            return [dict(r) for r in self.conn.execute(sql, args)]

    def execute(self, sql, args=()):
        with self.mutex:
            return self.conn.execute(sql, args)

    def backup(self, target):
        target = Path(target)
        # Never replace an existing backup or follow a symlink.
        fd = os.open(target, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        os.close(fd)
        with self.mutex, sqlite3.connect(target) as backup:
            self.conn.backup(backup)
            if backup.execute('PRAGMA integrity_check').fetchone()[0] != 'ok':
                raise RuntimeError('La copia de la base de datos no supera la comprobación de integridad')

    def close(self):
        self._resources.close()


def safe_name(name):
    name = unicodedata.normalize('NFC', str(name))
    name = re.sub(r'[\x00-\x1f\x7f/\\:*?"<>|]', '_', name).strip(' .')
    if not name or name in ('.', '..'):
        name = '_sin_nombre'
    if name.casefold().startswith('.gdd-'):
        name = '_' + name
    name = name.encode('utf-8')[:180].decode('utf-8', errors='ignore').rstrip(' .')
    if is_windows_device(name):
        return '_' + name.encode('utf-8')[:179].decode('utf-8', errors='ignore').rstrip(' .')
    return name


class SafeRoot:
    """No symlinks, including ancestors; fail if destination identity changes."""
    allows_link_recovery = True

    def __init__(self, path, identity=None):
        self.path = os.path.abspath(path)
        self.fd = self._open_bound_root() if identity is not None else self._open_root()
        try:
            self.identity = self._directory_identity(self.fd)
            if identity is not None and self.identity != tuple(identity):
                raise DestinationUnavailable()
        except BaseException:
            self.close()
            raise

    @staticmethod
    def _directory_identity(fd):
        info = os.fstat(fd)
        return info.st_dev, info.st_ino

    def _open_root(self):
        fd = os.open('/', os.O_RDONLY | os.O_DIRECTORY)
        try:
            for part in Path(self.path).parts[1:]:
                nxt = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=fd)
                os.close(fd)
                fd = nxt
        except BaseException:
            os.close(fd)
            raise
        return fd

    def _open_bound_root(self):
        try:
            return self._open_root()
        except OSError as error:
            if error.errno not in (errno.ENOENT, errno.ENOTDIR, errno.ELOOP,
                                   errno.ENODEV, errno.ENXIO, errno.ESTALE):
                raise
            raise DestinationUnavailable() from error

    def check(self):
        fd = self._open_bound_root()
        try:
            if self._directory_identity(fd) != self.identity:
                raise DestinationUnavailable()
        finally:
            os.close(fd)

    def check_parent(self, relative, opened):
        """Require the manifest parent to still name the held directory."""
        with self.parent(relative, create=False) as (current, _):
            if self._directory_identity(current) != self._directory_identity(opened):
                raise OSError('La carpeta de destino ha cambiado')

    @contextlib.contextmanager
    def parent(self, relative, create=True, *, writable=False):
        parts = relative.split('/')
        if any(not p or p in ('.', '..') or '\\' in p or '\x00' in p for p in parts):
            raise ValueError('Ruta no segura')
        self.check()
        fd = os.dup(self.fd)
        try:
            for part in parts[:-1]:
                if create:
                    try:
                        os.mkdir(part, mode=0o700, dir_fd=fd)
                    except FileExistsError:
                        pass
                nxt = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=fd)
                os.close(fd)
                fd = nxt
            yield fd, parts[-1]
        finally:
            os.close(fd)

    def mkdir(self, relative):
        with self.parent(relative + '/.directory'):
            pass

    def create_directory(self, name):
        os.mkdir(name, mode=0o700, dir_fd=self.fd)

    @staticmethod
    def open_file(parent, name, *, writable=False):
        access = (os.O_RDWR | os.O_CREAT) if writable else os.O_RDONLY
        return os.open(name, access | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600, dir_fd=parent)

    @staticmethod
    def stat_file(parent, name):
        return os.stat(name, dir_fd=parent, follow_symlinks=False)

    @staticmethod
    def fstat_file(fd):
        return os.fstat(fd)

    @staticmethod
    def free_bytes(fd, *, reclaim_partial=False):
        space = os.fstatvfs(fd)
        free = space.f_bavail * space.f_frsize
        return free + os.fstat(fd).st_blocks * 512 if reclaim_partial else free

    @staticmethod
    def unlink_file(parent, name):
        os.unlink(name, dir_fd=parent)

    @staticmethod
    def sync_parent(parent):
        os.fsync(parent)

    @staticmethod
    def publish_file(parent, part, final, fd, *, anonymous=False):
        if anonymous:
            os.link(f'/proc/self/fd/{fd}', final, dst_dir_fd=parent, follow_symlinks=True)
            return True
        return publish_noreplace(parent, part, final)

    def close(self):
        os.close(self.fd)

    def __enter__(self):
        return self

    def __exit__(self, *args):
        self.close()


if os.name == 'nt':
    SafeRoot = WindowsDestination
