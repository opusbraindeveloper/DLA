"""Build an isolated Ubuntu 24.04 x86_64 frozen-Python desktop candidate.

No installation, service management or live application access. Build tools come
from PyPI or a local wheelhouse with pinned hashes. The distro PyGObject/pycairo bindings
are copied into a private venv; their shared GTK/WebKit stack remains external.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path
import platform
import shutil
import subprocess
import sys
import venv

if __name__ == "__main__":
    sys.dont_write_bytecode = True

from source_snapshot import verify_snapshot

HERE = Path(__file__).resolve().parent


def run(arguments, *, env, log):
    with log.open("ab") as stream:
        subprocess.run([str(item) for item in arguments], check=True, env=env,
                       stdout=stream, stderr=subprocess.STDOUT)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source-root", type=Path, required=True,
                        help="isolated source snapshot; not a live installation")
    parser.add_argument("--source-commit", required=True)
    parser.add_argument("--source-repository", type=Path, required=True,
                        help="Explicit local Git object-store trust root")
    parser.add_argument("--source-manifest", type=Path, required=True,
                        help="Receipt generated from that repository and commit")
    parser.add_argument("--work-dir", type=Path, required=True)
    parser.add_argument("--wheelhouse", type=Path, help="use only local, hash-locked build wheels")
    parser.add_argument("--gi-root", type=Path, default=Path("/usr/lib/python3/dist-packages"))
    parser.add_argument("--media-backend-wheel", type=Path,
                        help="optional pinned yt-dlp wheel; verified by the spec and every worker")
    parser.add_argument("--media-ffmpeg", type=Path, help="optional pinned Linux host-runtime FFmpeg")
    parser.add_argument("--media-ffprobe", type=Path, help="matching pinned FFprobe; both are required")
    args = parser.parse_args()
    if bool(args.media_ffmpeg) != bool(args.media_ffprobe):
        parser.error("--media-ffmpeg and --media-ffprobe must be supplied together")
    if sys.platform != "linux" or platform.machine() != "x86_64" or sys.version_info[:2] != (3, 12):
        parser.error("This proof of concept targets Linux x86_64 with CPython 3.12 only")
    source = args.source_root.resolve(strict=True)
    assert (source / "drive_downloader/desktop.py").is_file()
    source_verification = verify_snapshot(args.source_repository, args.source_manifest,
                                          source, args.source_commit)
    work = args.work_dir.resolve()
    work.mkdir(parents=True, exist_ok=True)
    environment = dict(os.environ, PIP_CACHE_DIR=str(work / "pip-cache"),
                       PYINSTALLER_CONFIG_DIR=str(work / "pyinstaller-cache"),
                       DLA_SOURCE_ROOT=str(source), PYTHONNOUSERSITE="1",
                       PYTHONDONTWRITEBYTECODE="1",
                       # PyInstaller's base library collection traverses hashed sets.
                       PYTHONHASHSEED="0")
    if args.wheelhouse:
        wheelhouse = args.wheelhouse.resolve(strict=True)
        if not wheelhouse.is_dir():
            parser.error("--wheelhouse must be a local directory")
        for key in list(environment):
            if key.startswith('PIP_') and key != 'PIP_CACHE_DIR':
                environment.pop(key)
        environment['PIP_CONFIG_FILE'] = os.devnull
        wheel_source = ["--no-index", "--find-links", wheelhouse]
    else:
        wheel_source = ["--index-url", "https://pypi.org/simple"]
    for key in ('DLA_MEDIA_BACKEND_WHEEL', 'DLA_MEDIA_FFMPEG', 'DLA_MEDIA_FFPROBE'):
        environment.pop(key, None)
    if args.media_ffmpeg:
        environment['DLA_MEDIA_FFMPEG'] = str(args.media_ffmpeg.absolute())
        environment['DLA_MEDIA_FFPROBE'] = str(args.media_ffprobe.absolute())
    if args.media_backend_wheel:
        environment['DLA_MEDIA_BACKEND_WHEEL'] = str(args.media_backend_wheel.resolve(strict=True))
    venv_path = work / "venv"
    if not venv_path.exists():
        venv.EnvBuilder(with_pip=True).create(venv_path)
    python = venv_path / "bin/python"
    wheels = work / "wheels"
    wheels.mkdir(exist_ok=True)
    log = work / "build.log"
    run([python, "-m", "pip", "download", "--only-binary=:all:", "--require-hashes",
         *wheel_source, "--dest", wheels,
         "-r", HERE / "requirements-build.lock"], env=environment, log=log)
    run([python, "-m", "pip", "install", "--ignore-installed", "--no-index", "--find-links", wheels,
         "--require-hashes", "-r", HERE / "requirements-build.lock"], env=environment, log=log)
    site = venv_path / "lib/python3.12/site-packages"
    copied = []
    for pattern in ("gi", "cairo", "PyGObject-*.egg-info", "pycairo-*.egg-info"):
        matches = list(args.gi_root.glob(pattern))
        if not matches:
            raise RuntimeError(f"Missing compatible distro binding: {pattern}")
        for item in matches:
            target = site / item.name
            if item.is_dir():
                shutil.copytree(item, target, dirs_exist_ok=True)
            else:
                shutil.copy2(item, target)
            copied.append(str(item))
    run([python, "-m", "PyInstaller", "--noconfirm", "--clean", "--distpath", work / "dist",
         "--workpath", work / "build", HERE / "dla.spec"], env=environment, log=log)
    executable = work / "dist/dla-native-poc/dla-native-poc"
    checked = subprocess.run([str(python), str(HERE / "check_bundle.py"), "--bundle", str(executable.parent)],
                             check=True, env=environment, capture_output=True, text=True)
    if verify_snapshot(args.source_repository, args.source_manifest,
                       source, args.source_commit) != source_verification:
        raise RuntimeError("Source snapshot verification changed during the build")
    bundle_policy = json.loads(checked.stdout)
    (work / "bundle-policy.json").write_text(json.dumps(bundle_policy, indent=2) + "\n")
    result = {"source_commit": args.source_commit, "source_verification": source_verification,
              "bundle_policy": bundle_policy, "source_snapshot": str(source),
              "packaging_inputs_sha256": {str(path.relative_to(HERE)): hashlib.sha256(path.read_bytes()).hexdigest()
                                           for path in sorted(HERE.rglob("*")) if path.is_file() and path.suffix in (".py", ".spec", ".lock")},
              "python": sys.version, "platform": platform.platform(),
              "system_bindings_copied": copied, "executable": str(executable),
              "executable_sha256": hashlib.sha256(executable.read_bytes()).hexdigest(),
              "external_runtime": "distribution GTK3/WebKitGTK4.1, glibc and graphics/session stack",
              "self_contained_python": True, "self_contained_native_runtime": False}
    (work / "build-result.json").write_text(json.dumps(result, indent=2) + "\n")
    print(json.dumps(result, indent=2))


if __name__ == "__main__":
    main()
