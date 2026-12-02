"""Original DLA hook: GdkPixbuf GI metadata; distribution image loaders."""
from PyInstaller.utils.hooks.gi import GiModuleInfo


module_info = GiModuleInfo('GdkPixbuf', '2.0')
if not module_info.available:
    raise RuntimeError('GdkPixbuf GIR 2.0 is required on the build host')
binaries, datas, hiddenimports = module_info.collect_typelib_data()
