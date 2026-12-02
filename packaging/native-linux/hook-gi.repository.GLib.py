"""Original DLA hook: GI metadata only; use distribution GLib resources.

Uses PyInstaller's GiModuleInfo API, without its host-wide schema/locale
collection. This Linux candidate keeps GLibUnix available to the GI overrides.
"""
from PyInstaller.utils.hooks.gi import GiModuleInfo


module_info = GiModuleInfo('GLib', '2.0')
if not module_info.available:
    raise RuntimeError('GLib GIR 2.0 is required on the build host')
binaries, datas, hiddenimports = module_info.collect_typelib_data()
hiddenimports += ['gi.repository.GLibUnix']
