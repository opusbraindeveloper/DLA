"""Original DLA hook: GTK3 GI metadata; distribution fonts/themes/locales.

GiModuleInfo preserves overrides and dependent namespaces. GTK shared libraries
and their resources belong to the externally installed distribution runtime.
"""
from PyInstaller.utils.hooks.gi import GiModuleInfo


def hook(hook_api):
    module_info = GiModuleInfo('Gtk', '3.0', hook_api=hook_api)
    if not module_info.available:
        raise RuntimeError('Gtk GIR 3.0 is required on the build host')
    binaries, datas, hiddenimports = module_info.collect_typelib_data()
    hook_api.add_binaries(binaries)
    hook_api.add_datas(datas)
    hook_api.add_imports(*hiddenimports)
