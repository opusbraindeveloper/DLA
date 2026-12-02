"""Collect WebKit 4.1 introspection metadata; system libraries stay external."""
from PyInstaller.utils.hooks.gi import GiModuleInfo

module_info = GiModuleInfo("WebKit2", "4.1")
if not module_info.available:
    raise RuntimeError("WebKit2 GIR 4.1 is required on the build host")
binaries, datas, hiddenimports = module_info.collect_typelib_data()
