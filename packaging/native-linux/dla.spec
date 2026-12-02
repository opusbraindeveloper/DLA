"""Linux host-runtime candidate: freeze Python, use distribution GTK/WebKit.

Do not remove exclude_system_libraries to imply portability: this distribution's
WebKit helper paths are compiled absolute. A relocatable runtime needs its own
build and sandbox integration, followed by clean-system verification.
"""
import os
import sys
import tempfile
from PyInstaller.config import CONF
from pathlib import Path

source = Path(os.environ["DLA_SOURCE_ROOT"]).resolve(strict=True)
packaging = Path(SPECPATH)
sys.path[:0] = [str(source), str(packaging)]
from media_bundle import media_inputs, without_backend_bytecode, merge_inputs
analysis_workspace = tempfile.TemporaryDirectory(prefix='dla-backend-analysis-', dir=CONF["workpath"])
media_paths, media_data, media_imports = media_inputs(
    os.environ.get('DLA_MEDIA_BACKEND_WHEEL'), Path(analysis_workspace.name) / 'backend')
merge_binaries = merge_inputs(os.environ.get('DLA_MEDIA_FFMPEG'), os.environ.get('DLA_MEDIA_FFPROBE'))
a = Analysis(
    [str(packaging / "launcher.py")],
    pathex=[str(source), *media_paths],
    binaries=[],
    datas=[(str(source / "drive_downloader/static"), "drive_downloader/static"),
           (str(source / "drive_downloader/gallery_runtime"), "drive_downloader/gallery_runtime"), *media_data],
    hiddenimports=["gi.repository.Gtk", "gi.repository.WebKit2", *media_imports],
    hookspath=[str(packaging)],
    hooksconfig={"gi": {"versions": {"Gtk": "3.0", "WebKit2": "4.1", "JavaScriptCore": "4.1", "Soup": "3.0"},
                         "icons": [], "themes": [], "languages": ["en", "es"]}},
    excludes=["tkinter", "pytest", "unittest", "setuptools", "wheel", "pip"],
    noarchive=False,
)
a.exclude_system_libraries()
# Explicit pinned host-runtime tools; their distro libraries remain external.
a.binaries += merge_binaries
a.pure = without_backend_bytecode(a.pure)
pyz = PYZ(a.pure)
exe = EXE(pyz, a.scripts, [], exclude_binaries=True, name="dla-native-poc",
          debug=False, bootloader_ignore_signals=False, strip=False, upx=False,
          console=True)
coll = COLLECT(exe, a.binaries, a.datas, strip=False, upx=False, name="dla-native-poc")

# Analysis and collection have finished reading the temporary backend source.
analysis_workspace.cleanup()
