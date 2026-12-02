"""Confined local V1 runner for the narrow two-Period H264 DASH profile.

This candidate is neither queue nor publication integration. It resolves every
fixture path through pinned directory descriptors and reuses reviewed J3/J4
planning, staging and single-track assembly.
"""
from dataclasses import dataclass
import fcntl
import hashlib
import json
import math
import os
from pathlib import Path, PurePosixPath
import re
import secrets
import stat
import sys
import time
from urllib.parse import urlsplit

from .media_dash import DASHPlanError, DASHResource, parse_mpd, plan_representation
from .media_dash_assembly import DASHAssemblyGroup, stage_dash_group
from .media_dash_final import assemble_dash_track, prove_dash_continuous_inputs
from .media_dash_periods import resolve_dash_overlaps
from .media_merge import MergeBackend
from .media_process import WorkerError


LOCAL_ORIGIN = 'v1.local'
MAX_MPD_BYTES = 2 * 1024 * 1024
MAX_RESOURCE_BYTES = 8 * 1024 * 1024
# Cooperative reservations account only for retained media bytes. JSON
# metadata overhead is separately bounded by MAX_RETENTION_MANIFEST_BYTES.
MAX_TOTAL_BYTES = 32 * 1024 * 1024
MAX_RETAINED_RUNS = 4
MAX_RETAINED_MEDIA_BYTES = 128 * 1024 * 1024
MAX_RETENTION_MANIFEST_BYTES = 64 * 1024
RETENTION_DIRECTORY = '.dla-v1-retained'


def _identity(info):
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns


def _node_identity(info):
    return info.st_dev, info.st_ino, stat.S_IFMT(info.st_mode)


def _check(cancel_event):
    if cancel_event is not None:
        if not callable(getattr(cancel_event, 'is_set', None)):
            raise DASHPlanError('v1_argument_invalid')
        if cancel_event.is_set():
            raise WorkerError('cancelled')


def _deadline_check(deadline, cancel_event):
    _check(cancel_event)
    if time.monotonic() >= deadline:
        raise WorkerError('timeout')


def _require_platform():
    """The retained-stage bridge requires Linux procfs and has no fallback."""
    if sys.platform != 'linux' or not os.path.isdir('/proc/self/fd'):
        raise DASHPlanError('v1_linux_proc_required')


def _parts(value):
    if not isinstance(value, (str, os.PathLike)):
        raise DASHPlanError('v1_path_invalid')
    path = PurePosixPath(os.fspath(value))
    if path.is_absolute() or not path.parts or any(part in ('', '.', '..') for part in path.parts):
        raise DASHPlanError('v1_path_invalid')
    return path.parts


def _open_root(path, cancel_event):
    """Open an absolute directory without following any component."""
    _check(cancel_event)
    raw = os.fspath(path)
    path = PurePosixPath(raw)
    if not path.is_absolute() or any(part in ('.', '..') for part in path.parts[1:]):
        raise DASHPlanError('v1_root_invalid')
    flags = os.O_RDONLY | os.O_CLOEXEC | os.O_DIRECTORY | os.O_NOFOLLOW
    current = os.open('/', flags)
    try:
        for component in path.parts[1:]:
            _check(cancel_event)
            following = os.open(component, flags, dir_fd=current)
            os.close(current)
            current = following
        return current
    except BaseException:
        os.close(current)
        raise


def _open_parent(root_fd, relative, cancel_event):
    parts = _parts(relative)
    current = os.dup(root_fd)
    flags = os.O_RDONLY | os.O_CLOEXEC | os.O_DIRECTORY | os.O_NOFOLLOW
    try:
        for component in parts[:-1]:
            _check(cancel_event)
            following = os.open(component, flags, dir_fd=current)
            os.close(current)
            current = following
        return current, parts[-1]
    except BaseException:
        os.close(current)
        raise


@dataclass
class _OpenedLocal:
    fd: int
    parent_fd: int
    leaf: str
    identity: tuple[int, int, int, int, int]
    sha256: str

    def close(self):
        os.close(self.fd)
        os.close(self.parent_fd)


def _named_regular_identity(parent_fd, leaf):
    try:
        info = os.stat(leaf, dir_fd=parent_fd, follow_symlinks=False)
    except OSError as error:
        raise DASHPlanError('v1_path_changed') from error
    if not stat.S_ISREG(info.st_mode):
        raise DASHPlanError('v1_path_changed')
    return _identity(info)


def _read_regular(root_fd, relative, limit, cancel_event):
    """Read only a prevalidated size and retain the exact path binding."""
    parent_fd, leaf = _open_parent(root_fd, relative, cancel_event)
    try:
        fd = os.open(leaf, os.O_RDONLY | os.O_CLOEXEC | os.O_NONBLOCK |
                     os.O_NOFOLLOW, dir_fd=parent_fd)
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            raise DASHPlanError('v1_file_invalid')
        if not 1 <= info.st_size <= limit:
            raise DASHPlanError('v1_file_limit')
        expected = _identity(info)
        digest = hashlib.sha256()
        chunks = []
        offset = 0
        while offset < info.st_size:
            _check(cancel_event)
            data = os.pread(fd, min(1024 * 1024, info.st_size - offset), offset)
            if not data:
                raise DASHPlanError('v1_path_changed')
            chunks.append(data)
            digest.update(data)
            offset += len(data)
        body = b''.join(chunks)
        if len(body) != info.st_size or _identity(os.fstat(fd)) != expected or \
                _named_regular_identity(parent_fd, leaf) != expected:
            raise DASHPlanError('v1_path_changed')
        return _OpenedLocal(fd, parent_fd, leaf, expected, digest.hexdigest()), body
    except BaseException:
        if 'fd' in locals():
            os.close(fd)
        os.close(parent_fd)
        raise


def _revalidate(opened):
    if _identity(os.fstat(opened.fd)) != opened.identity or \
            _named_regular_identity(opened.parent_fd, opened.leaf) != opened.identity:
        raise DASHPlanError('v1_path_changed')


def _profile(manifest):
    representations = manifest.representations
    if len(representations) != 2 or [item.key[0] for item in representations] != [0, 1]:
        raise DASHPlanError('v1_two_period_profile_required')
    for item in representations:
        metadata = dict(item.metadata)
        if (metadata.get('mimeType') != 'video/mp4' or
                metadata.get('contentType') not in (None, 'video') or
                not metadata.get('codecs', '').startswith('avc1.')):
            raise DASHPlanError('v1_video_only_profile_required')
    return representations


def _resource_name(resource):
    if not isinstance(resource, DASHResource) or resource.offset is not None or resource.length is not None:
        raise DASHPlanError('v1_resource_unsupported')
    parsed = urlsplit(resource.url)
    if (parsed.scheme != 'https' or parsed.netloc != LOCAL_ORIGIN or parsed.query or
            parsed.fragment or parsed.username is not None or '%' in parsed.path or
            not parsed.path.startswith('/')):
        raise DASHPlanError('v1_resource_unsupported')
    return '/'.join(_parts(parsed.path[1:]))


def _open_resources(plans, root_fd, cancel_event):
    descriptors = {}
    opened = []
    total = 0
    try:
        for plan in plans:
            for segment in plan.segments:
                for resource in (segment.initialization, segment.resource):
                    _check(cancel_event)
                    if resource is None or resource in descriptors:
                        continue
                    item, body = _read_regular(root_fd, _resource_name(resource),
                                               MAX_RESOURCE_BYTES, cancel_event)
                    opened.append(item)
                    total += len(body)
                    if total > MAX_TOTAL_BYTES:
                        raise DASHPlanError('v1_resource_limit')
                    descriptors[resource] = item.fd, item.sha256
        return descriptors, opened, total
    except BaseException:
        for item in opened:
            item.close()
        raise


def _close_stages(stage_fds):
    """Close retained-stage descriptors without deleting any pathname."""
    for fd in stage_fds:
        os.close(fd)


def _private(info, kind, mode):
    return (kind(info.st_mode) and info.st_uid == os.geteuid() and
            stat.S_IMODE(info.st_mode) == mode)


def _bounded_names(directory_fd, maximum, deadline, cancel_event):
    names = []
    with os.scandir(directory_fd) as entries:
        for entry in entries:
            _deadline_check(deadline, cancel_event)
            if len(names) >= maximum:
                raise DASHPlanError('v1_retention_limit')
            names.append(entry.name)
    return tuple(names)


def _write_json_at(directory_fd, name, value, deadline, cancel_event):
    _deadline_check(deadline, cancel_event)
    body = json.dumps(value, sort_keys=True, separators=(',', ':')).encode('ascii')
    if not 1 <= len(body) <= MAX_RETENTION_MANIFEST_BYTES:
        raise DASHPlanError('v1_retention_manifest_invalid')
    fd = os.open(name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_CLOEXEC |
                 os.O_NONBLOCK | os.O_NOFOLLOW, 0o600, dir_fd=directory_fd)
    try:
        info = os.fstat(fd)
        if not _private(info, stat.S_ISREG, 0o600) or info.st_nlink != 1 or info.st_size:
            raise DASHPlanError('v1_retention_manifest_invalid')
        view = memoryview(body)
        while view:
            _deadline_check(deadline, cancel_event)
            written = os.write(fd, view)
            if written <= 0:
                raise DASHPlanError('v1_retention_manifest_invalid')
            view = view[written:]
        os.fsync(fd)
    finally:
        os.close(fd)
    os.fsync(directory_fd)


def _no_duplicate_pairs(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError()
        result[key] = value
    return result


def _read_json_at(directory_fd, name, deadline, cancel_event):
    _deadline_check(deadline, cancel_event)
    fd = os.open(name, os.O_RDONLY | os.O_CLOEXEC | os.O_NONBLOCK |
                 os.O_NOFOLLOW, dir_fd=directory_fd)
    try:
        info = os.fstat(fd)
        if (not _private(info, stat.S_ISREG, 0o600) or info.st_nlink != 1 or
                not 1 <= info.st_size <= MAX_RETENTION_MANIFEST_BYTES):
            raise DASHPlanError('v1_retention_manifest_invalid')
        body = os.pread(fd, info.st_size + 1, 0)
        _deadline_check(deadline, cancel_event)
        if len(body) != info.st_size or _identity(os.fstat(fd)) != _identity(info):
            raise DASHPlanError('v1_retention_manifest_invalid')
        value = json.loads(body, object_pairs_hook=_no_duplicate_pairs)
        if not isinstance(value, dict):
            raise DASHPlanError('v1_retention_manifest_invalid')
        return value
    except DASHPlanError:
        raise
    except (OSError, ValueError, TypeError, UnicodeError) as error:
        raise DASHPlanError('v1_retention_manifest_invalid') from error
    finally:
        os.close(fd)


def _open_retention(root_fd):
    try:
        os.mkdir(RETENTION_DIRECTORY, 0o700, dir_fd=root_fd)
        os.fsync(root_fd)
    except FileExistsError:
        pass
    fd = os.open(RETENTION_DIRECTORY, os.O_RDONLY | os.O_CLOEXEC |
                 os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=root_fd)
    if not _private(os.fstat(fd), stat.S_ISDIR, 0o700):
        os.close(fd)
        raise DASHPlanError('v1_retention_invalid')
    return fd


def _hash_retained(fd, info, deadline, cancel_event):
    if not 0 <= info.st_size <= MAX_TOTAL_BYTES:
        raise DASHPlanError('v1_retention_limit')
    digest = hashlib.sha256()
    offset = 0
    while offset < info.st_size:
        _deadline_check(deadline, cancel_event)
        data = os.pread(fd, min(1024 * 1024, info.st_size - offset), offset)
        if not data:
            raise DASHPlanError('v1_retention_changed')
        digest.update(data)
        offset += len(data)
    if _identity(os.fstat(fd)) != _identity(info):
        raise DASHPlanError('v1_retention_changed')
    return digest.hexdigest()


def _retained_files(run_fd, names, deadline, cancel_event):
    result = []
    total = 0
    for name in sorted(set(names) & {'period-0.mp4', 'period-1.mp4'}):
        _deadline_check(deadline, cancel_event)
        fd = os.open(name, os.O_RDONLY | os.O_CLOEXEC | os.O_NONBLOCK |
                     os.O_NOFOLLOW, dir_fd=run_fd)
        try:
            info = os.fstat(fd)
            if not _private(info, stat.S_ISREG, 0o600) or info.st_nlink != 1:
                raise DASHPlanError('v1_retention_unknown')
            total += info.st_size
            if total > MAX_TOTAL_BYTES:
                raise DASHPlanError('v1_retention_limit')
            result.append({'name': name, 'bytes': info.st_size,
                           'sha256': _hash_retained(fd, info, deadline, cancel_event)})
        finally:
            os.close(fd)
    return result


def _current_retained_files(run_fd, run_id, deadline, cancel_event):
    names = set(_bounded_names(run_fd, 5, deadline, cancel_event))
    allowed = {'reservation.json', 'success.json', 'error.json',
               'period-0.mp4', 'period-1.mp4'}
    if ('reservation.json' not in names or not names <= allowed or
            {'success.json', 'error.json'} <= names):
        raise DASHPlanError('v1_retention_unknown')
    reservation = _read_json_at(run_fd, 'reservation.json', deadline, cancel_event)
    if reservation != {
            'run_id': run_id, 'schema_version': 1,
            'reservation_media_bytes': MAX_TOTAL_BYTES,
            'profile': 'dash-video-only-h264-two-period-v1'}:
        raise DASHPlanError('v1_retention_manifest_invalid')
    return names, _retained_files(run_fd, names, deadline, cancel_event)


def _validate_terminal(value, run_id, files, status):
    expected = {'schema_version', 'run_id', 'profile', 'status', 'stages'}
    if status == 'success':
        expected |= {'manifest_sha256', 'output_sha256'}
    else:
        expected |= {'error_code'}
    if (set(value) != expected or value.get('schema_version') != 1 or
            value.get('run_id') != run_id or
            value.get('profile') != 'dash-video-only-h264-two-period-v1' or
            value.get('status') != status or value.get('stages') != files):
        raise DASHPlanError('v1_retention_manifest_invalid')
    digests = ('manifest_sha256', 'output_sha256') if status == 'success' else ()
    if any(not isinstance(value.get(key), str) or
           not re.fullmatch(r'[0-9a-f]{64}', value[key]) for key in digests):
        raise DASHPlanError('v1_retention_manifest_invalid')
    if status == 'success' and [item['name'] for item in files] != \
            ['period-0.mp4', 'period-1.mp4']:
        raise DASHPlanError('v1_retention_manifest_invalid')
    if status == 'error' and (not isinstance(value.get('error_code'), str) or
            not re.fullmatch(r'[A-Za-z_][A-Za-z0-9_]{0,95}', value['error_code'])):
        raise DASHPlanError('v1_retention_manifest_invalid')


def _validate_retained_run(retention_fd, name, deadline, cancel_event):
    if not re.fullmatch(r'run-[0-9a-f]{32}', name):
        raise DASHPlanError('v1_retention_unknown')
    run_fd = os.open(name, os.O_RDONLY | os.O_CLOEXEC | os.O_DIRECTORY |
                     os.O_NOFOLLOW, dir_fd=retention_fd)
    try:
        if not _private(os.fstat(run_fd), stat.S_ISDIR, 0o700):
            raise DASHPlanError('v1_retention_unknown')
        run_id = name[4:]
        names, files = _current_retained_files(
            run_fd, run_id, deadline, cancel_event)
        if 'success.json' in names:
            _validate_terminal(_read_json_at(run_fd, 'success.json', deadline, cancel_event),
                               run_id, files, 'success')
        elif 'error.json' in names:
            _validate_terminal(_read_json_at(run_fd, 'error.json', deadline, cancel_event),
                               run_id, files, 'error')
    finally:
        os.close(run_fd)


def _reserve_retention(root_fd, deadline, cancel_event):
    """Reserve one slot using an advisory, nonblocking cooperative lock."""
    _deadline_check(deadline, cancel_event)
    retention_fd = _open_retention(root_fd)
    lock_fd = None
    try:
        initial_names = set(_bounded_names(
            retention_fd, MAX_RETAINED_RUNS + 1, deadline, cancel_event))
        if '.lock' not in initial_names and initial_names:
            raise DASHPlanError('v1_retention_invalid')
        lock_flags = os.O_RDWR | os.O_CLOEXEC | os.O_NONBLOCK | os.O_NOFOLLOW
        if not initial_names:
            lock_flags |= os.O_CREAT
        lock_fd = os.open('.lock', lock_flags, 0o600, dir_fd=retention_fd)
        lock_info = os.fstat(lock_fd)
        if (not _private(lock_info, stat.S_ISREG, 0o600) or
                lock_info.st_nlink != 1 or lock_info.st_size != 0):
            raise DASHPlanError('v1_retention_invalid')
        try:
            fcntl.flock(lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise DASHPlanError('v1_retention_busy') from None
        _deadline_check(deadline, cancel_event)
        names = set(_bounded_names(retention_fd, MAX_RETAINED_RUNS + 1,
                                   deadline, cancel_event))
        if '.lock' not in names:
            raise DASHPlanError('v1_retention_invalid')
        runs = sorted(names - {'.lock'})
        for name in runs:
            _validate_retained_run(retention_fd, name, deadline, cancel_event)
        if (len(runs) >= MAX_RETAINED_RUNS or
                (len(runs) + 1) * MAX_TOTAL_BYTES > MAX_RETAINED_MEDIA_BYTES):
            raise DASHPlanError('v1_retention_limit')
        for _ in range(16):
            _deadline_check(deadline, cancel_event)
            run_id = secrets.token_hex(16)
            name = 'run-' + run_id
            try:
                os.mkdir(name, 0o700, dir_fd=retention_fd)
                break
            except FileExistsError:
                continue
        else:
            raise DASHPlanError('v1_retention_create_failed')
        run_fd = os.open(name, os.O_RDONLY | os.O_CLOEXEC | os.O_DIRECTORY |
                         os.O_NOFOLLOW, dir_fd=retention_fd)
        if not _private(os.fstat(run_fd), stat.S_ISDIR, 0o700):
            os.close(run_fd)
            raise DASHPlanError('v1_retention_invalid')
        try:
            _write_json_at(run_fd, 'reservation.json', {
                'run_id': run_id, 'schema_version': 1,
                'reservation_media_bytes': MAX_TOTAL_BYTES,
                'profile': 'dash-video-only-h264-two-period-v1'}, deadline, cancel_event)
            os.fsync(retention_fd)
        except BaseException:
            os.close(run_fd)
            raise
        return run_fd, run_id
    finally:
        if lock_fd is not None:
            try:
                fcntl.flock(lock_fd, fcntl.LOCK_UN)
            finally:
                os.close(lock_fd)
        os.close(retention_fd)


def _create_stage(run_fd, index):
    name = f'period-{index}.mp4'
    fd = os.open(name, os.O_RDWR | os.O_CREAT | os.O_EXCL | os.O_CLOEXEC |
                 os.O_NONBLOCK | os.O_NOFOLLOW, 0o600, dir_fd=run_fd)
    info = os.fstat(fd)
    access = fcntl.fcntl(fd, fcntl.F_GETFL) & os.O_ACCMODE
    if (not _private(info, stat.S_ISREG, 0o600) or info.st_nlink != 1 or
            info.st_size != 0 or access != os.O_RDWR):
        os.close(fd)
        raise DASHPlanError('v1_stage_invalid')
    return name, fd


def _readonly_stage(run_fd, name, writer_fd, receipt, deadline, cancel_event):
    _deadline_check(deadline, cancel_event)
    writer = os.fstat(writer_fd)
    access = fcntl.fcntl(writer_fd, fcntl.F_GETFL) & os.O_ACCMODE
    if (not _private(writer, stat.S_ISREG, 0o600) or writer.st_nlink != 1 or
            access != os.O_RDWR or not 1 <= writer.st_size <= MAX_TOTAL_BYTES or
            not isinstance(receipt, dict) or receipt.get('bytes') != writer.st_size):
        raise DASHPlanError('v1_stage_invalid')
    if _named_regular_identity(run_fd, name) != _identity(writer):
        raise DASHPlanError('v1_stage_changed')
    digest = _hash_retained(writer_fd, writer, deadline, cancel_event)
    if receipt.get('sha256') != digest:
        raise DASHPlanError('v1_stage_changed')
    readonly = os.open(f'/proc/self/fd/{writer_fd}', os.O_RDONLY | os.O_CLOEXEC |
                       os.O_NONBLOCK)
    try:
        opened = os.fstat(readonly)
        read_access = fcntl.fcntl(readonly, fcntl.F_GETFL) & os.O_ACCMODE
        if read_access != os.O_RDONLY or _identity(opened) != _identity(writer):
            raise DASHPlanError('v1_stage_changed')
        return readonly, {'name': name, 'bytes': writer.st_size, 'sha256': digest}
    except BaseException:
        os.close(readonly)
        raise


def _terminal_payload(run_id, status, stages, **values):
    return {'schema_version': 1, 'run_id': run_id,
            'profile': 'dash-video-only-h264-two-period-v1',
            'status': status, 'stages': stages, **values}


def _error_code(error):
    value = str(error)
    return value if re.fullmatch(r'[A-Za-z_][A-Za-z0-9_]{0,95}', value) \
        else type(error).__name__


def _stage_plans(plans, descriptors, run_fd, stage_reads, stage_writers,
                 stage_entries, deadline, cancel_event):
    """Stage periods without creating a file after the media budget is spent."""
    retained_media_bytes = 0
    for index, plan in enumerate(plans):
        _deadline_check(deadline, cancel_event)
        remaining_media_bytes = MAX_TOTAL_BYTES - retained_media_bytes
        if remaining_media_bytes <= 0:
            raise DASHPlanError('v1_stage_limit')
        name, writer_fd = _create_stage(run_fd, index)
        stage_writers.append(writer_fd)
        receipt = stage_dash_group(
            DASHAssemblyGroup(plan), descriptors, writer_fd,
            max_bytes=remaining_media_bytes,
            timeout=max(0.001, deadline - time.monotonic()),
            cancel_event=cancel_event)
        os.fsync(writer_fd)
        readonly_fd, entry = _readonly_stage(
            run_fd, name, writer_fd, receipt, deadline, cancel_event)
        if entry['bytes'] > remaining_media_bytes:
            os.close(readonly_fd)
            raise DASHPlanError('v1_stage_limit')
        stage_reads.append(readonly_fd)
        stage_entries.append(entry)
        retained_media_bytes += entry['bytes']
        os.close(writer_fd)
        stage_writers.remove(writer_fd)
    return retained_media_bytes


def _fraction(value):
    return f'{value.numerator}/{value.denominator}'


def run_local_video_candidate(media_root, mpd_name, output_name, *, ffmpeg, ffprobe,
                              max_output_bytes=8 * 1024 * 1024,
                              cancel_event=None, timeout=60):
    """Execute the confined V1 candidate and return a non-public receipt."""
    _require_platform()
    _check(cancel_event)
    if (type(max_output_bytes) is not int or
            not 1024 <= max_output_bytes <= 2**63 - 1 or
            isinstance(timeout, bool) or not isinstance(timeout, (int, float)) or
            not math.isfinite(timeout) or timeout <= 0):
        raise DASHPlanError('v1_argument_invalid')
    deadline = time.monotonic() + timeout
    root_fd = _open_root(media_root, cancel_event)
    mpd = None
    resources = []
    stage_reads = []
    stage_writers = []
    stage_entries = []
    run_fd = None
    run_id = None
    output_fd = output_parent = None
    try:
        _deadline_check(deadline, cancel_event)
        mpd, body = _read_regular(root_fd, mpd_name, MAX_MPD_BYTES, cancel_event)
        manifest = parse_mpd(body, f'https://{LOCAL_ORIGIN}/{PurePosixPath(*_parts(mpd_name))}')
        representations = _profile(manifest)
        plans = tuple(plan_representation(item) for item in representations)
        selection = resolve_dash_overlaps(
            plans, timeout=max(0.001, deadline - time.monotonic()),
            cancel_event=cancel_event)
        descriptors, resources, downloaded = _open_resources(plans, root_fd, cancel_event)
        _revalidate(mpd)
        run_fd, run_id = _reserve_retention(root_fd, deadline, cancel_event)
        retained_media_bytes = _stage_plans(
            plans, descriptors, run_fd, stage_reads, stage_writers,
            stage_entries, deadline, cancel_event)
        for item in resources:
            _revalidate(item)
        proof = prove_dash_continuous_inputs(plans, selection, descriptors, stage_reads,
                                            timeout=max(0.001, deadline - time.monotonic()),
                                            cancel_event=cancel_event)
        if proof.compatibility.track.handler != b'vide' or proof.compatibility.track.format != b'avc1':
            raise DASHPlanError('v1_h264_profile_required')
        output_parent, output_leaf = _open_parent(root_fd, output_name, cancel_event)
        try:
            output_fd = os.open(
                output_leaf, os.O_CREAT | os.O_EXCL | os.O_RDWR | os.O_CLOEXEC |
                os.O_NONBLOCK | os.O_NOFOLLOW, 0o600, dir_fd=output_parent)
        except FileExistsError as error:
            raise DASHPlanError('v1_output_exists') from error
        output_node = _node_identity(os.fstat(output_fd))
        receipt = assemble_dash_track(proof, MergeBackend(Path(ffmpeg), Path(ffprobe)),
                                      output_fd, max_output_bytes=max_output_bytes,
                                      timeout=max(0.001, deadline - time.monotonic()),
                                      cancel_event=cancel_event)
        named_output = os.stat(output_leaf, dir_fd=output_parent, follow_symlinks=False)
        if _node_identity(named_output) != output_node or _node_identity(os.fstat(output_fd)) != output_node:
            raise DASHPlanError('v1_output_changed')
        names, retained = _current_retained_files(
            run_fd, run_id, deadline, cancel_event)
        if names != {'reservation.json', 'period-0.mp4', 'period-1.mp4'}:
            raise DASHPlanError('v1_retention_unknown')
        if (retained != stage_entries or
                sum(item['bytes'] for item in retained) != retained_media_bytes):
            raise DASHPlanError('v1_retention_changed')
        _write_json_at(
            run_fd, 'success.json',
            _terminal_payload(run_id, 'success', retained,
                              manifest_sha256=mpd.sha256,
                              output_sha256=receipt['sha256']),
            deadline, cancel_event)
        placements = {item.representation_key: item for item in proof.selection.schedule.periods}
        bounds = []
        for period in proof.periods:
            placement = placements[period.representation_key]
            selected = [item for item in proof.selection.segments
                        if item.representation_key == period.representation_key]
            bounds.append({'period': period.representation_key[0],
                           'origin': _fraction(placement.period_start),
                           'visible_start': _fraction(selected[0].visible_start),
                           'visible_end': _fraction(selected[-1].visible_end),
                           'staged_sha256': period.staged.sha256})
        return {'profile': 'dash-video-only-h264-two-period-v1',
                'manifest_sha256': mpd.sha256,
                'manifest_tree_sha256': manifest.tree_sha256,
                'downloaded_bytes': downloaded, 'period_bounds': bounds,
                'retention': {
                    'run_id': run_id,
                    'relative_path': f'{RETENTION_DIRECTORY}/run-{run_id}',
                    'reservation_media_bytes': MAX_TOTAL_BYTES,
                    'actual_media_bytes': retained_media_bytes,
                    'status': 'success'},
                'assembly': receipt, 'queue_integrated': False, 'published': False}
    except BaseException as error:
        if run_fd is not None and run_id is not None:
            try:
                names, retained = _current_retained_files(
                    run_fd, run_id, deadline, cancel_event)
                if not ({'success.json', 'error.json'} & names):
                    _write_json_at(
                        run_fd, 'error.json',
                        _terminal_payload(run_id, 'error', retained,
                                          error_code=_error_code(error)),
                        deadline, cancel_event)
                error.retention = {
                    'run_id': run_id,
                    'relative_path': f'{RETENTION_DIRECTORY}/run-{run_id}',
                    'reservation_media_bytes': MAX_TOTAL_BYTES,
                    'status': 'error'}
            except BaseException:
                # The visible reservation remains incomplete and counts as a
                # full slot if a terminal manifest cannot be written safely.
                try:
                    error.retention = {
                        'run_id': run_id,
                        'relative_path': f'{RETENTION_DIRECTORY}/run-{run_id}',
                        'reservation_media_bytes': MAX_TOTAL_BYTES,
                        'status': 'incomplete'}
                except BaseException:
                    pass
        raise
    finally:
        if output_fd is not None:
            os.close(output_fd)
        if output_parent is not None:
            os.close(output_parent)
        _close_stages(stage_writers)
        _close_stages(stage_reads)
        if run_fd is not None:
            os.close(run_fd)
        for item in resources:
            item.close()
        if mpd is not None:
            mpd.close()
        os.close(root_fd)
