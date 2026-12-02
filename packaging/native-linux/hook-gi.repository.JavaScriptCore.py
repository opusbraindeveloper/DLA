"""Collect the WebKit 4.1 JavaScriptCore introspection dependency."""
from PyInstaller.utils.hooks.gi import GiModuleInfo

module_info = GiModuleInfo("JavaScriptCore", "4.1")
if not module_info.available:
    raise RuntimeError("JavaScriptCore GIR 4.1 is required on the build host")
binaries, datas, hiddenimports = module_info.collect_typelib_data()
