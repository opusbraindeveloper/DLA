"""Original DLA hook: Gio GI metadata; distribution modules and MIME data."""
from PyInstaller.utils.hooks.gi import GiModuleInfo


module_info = GiModuleInfo('Gio', '2.0')
if not module_info.available:
    raise RuntimeError('Gio GIR 2.0 is required on the build host')
binaries, datas, hiddenimports = module_info.collect_typelib_data()
hiddenimports += ['gi.repository.GioUnix']
