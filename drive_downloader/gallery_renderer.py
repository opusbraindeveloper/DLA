"""Supervise a Linux renderer with a provisioned private runtime."""
import json
import os
from pathlib import Path
import stat
import subprocess
import sys
from threading import Lock
from time import monotonic

from .http_transport import PinnedHTTPClient, validate_url
from .media_process import WorkerError, run_worker
from .render_http import RenderHTTP
from .source_review import AUDIO_EXT, FILE_EXT, IMAGE_EXT, VIDEO_EXT, GalleryRenderUnavailable


DATA = Path(__file__).with_name('gallery_runtime')
FRAME_LIMIT = 64 * 1024
INSTALLED_RUNTIME = Path('/usr/lib/downloadanything-gallery')
LINK_EXTENSIONS = sorted(AUDIO_EXT | FILE_EXT | IMAGE_EXT | VIDEO_EXT)


def installed_renderer():
    """Use a system-installed runtime, if present and protected from user writes."""
    try:
        for path in (*reversed(INSTALLED_RUNTIME.parents), INSTALLED_RUNTIME):
            info = path.lstat()
            if not stat.S_ISDIR(info.st_mode) or info.st_uid != 0 or info.st_mode & 0o022:
                return None
        return GalleryRenderer(INSTALLED_RUNTIME)
    except (OSError, ValueError):
        return None


class GalleryRenderer:
    def __init__(self, runtime):
        self.runtime = Path(runtime).absolute()
        if (not sys.platform.startswith('linux') or not Path('/usr/bin/bwrap').is_file()
                or not (self.runtime / 'node').is_file() or not os.access(self.runtime / 'node', os.X_OK)
                or not (self.runtime / 'chromium/chrome-headless-shell').is_file()
                or not (self.runtime / 'playwright/package.json').is_file()
                or not (self.runtime / 'nss').is_dir()):
            raise ValueError('El entorno de revisión dinámica de Linux está incompleto.')
        self.slot = Lock()

    def __call__(self, page, *, deadline):
        if not self.slot.acquire(blocking=False):
            raise GalleryRenderUnavailable
        try:
            remaining = deadline - monotonic()
            if remaining <= 0:
                raise GalleryRenderUnavailable
            executable = str(Path(sys.executable).absolute())
            argv = [executable] if getattr(sys, 'frozen', False) else [executable, '-B', '-m', 'drive_downloader']
            raw = run_worker([*argv, '--gallery-render-worker', str(self.runtime)],
                             json.dumps({'page': page, 'deadline': deadline}).encode(), timeout=remaining,
                             max_output=128 * 1024)
            result = json.loads(raw)
            return result['assets'], result['limited']
        except (WorkerError, ValueError, KeyError, TypeError):
            raise GalleryRenderUnavailable from None
        finally:
            self.slot.release()


def worker(runtime):
    try:
        request = json.loads(sys.stdin.buffer.read(FRAME_LIMIT + 1))
        page = validate_url(request['page'])
        deadline = min(float(request['deadline']), monotonic() + 20)
        if not monotonic() < deadline:
            return 1
        result = _run_driver(Path(runtime), page, deadline)
        print(json.dumps(result, separators=(',', ':')))
    except (OSError, subprocess.SubprocessError, ValueError, KeyError, TypeError):
        return 1
    return 0


def _run_driver(runtime, page, deadline):
    transport = PinnedHTTPClient(connect_timeout=2, read_timeout=2, dns_timeout=2)
    backend = RenderHTTP(transport, deadline)
    command = [str(runtime / 'node'), str(DATA / 'driver.cjs')]
    env = {'PATH': '/usr/bin:/bin', 'LANG': 'C.UTF-8', 'TMPDIR': '/tmp',
           'DLA_GALLERY_RUNTIME': str(runtime), 'DLA_GALLERY_BROWSER': str(DATA / 'browser.sh')}
    with subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                          stderr=subprocess.DEVNULL, env=env) as browser:
        try:
            def send(frame):
                browser.stdin.write(json.dumps(frame, separators=(',', ':')).encode() + b'\n')
                browser.stdin.flush()

            send({'page': page, 'milliseconds': max(1, int((deadline - monotonic()) * 1000) - 300),
                  'linkExtensions': LINK_EXTENSIONS})
            for _ in range(64):
                line = browser.stdout.readline(FRAME_LIMIT + 1)
                if not line or len(line) > FRAME_LIMIT:
                    break
                frame = json.loads(line)
                if 'assets' in frame:
                    return {'assets': frame['assets'], 'limited': backend.limited or frame['limited']}
                reply = backend.fetch(frame['method'], frame['kind'], frame['url'])
                send({'id': frame['id'], **(reply if reply is not None else {'denied': True})})
        finally:
            browser.stdin.close()
            if browser.poll() is None:
                try:
                    browser.wait(timeout=.15)
                except subprocess.TimeoutExpired:
                    browser.kill()
        raise ValueError('Incomplete browser result')
