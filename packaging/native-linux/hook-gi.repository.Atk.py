"""Original DLA hook: Atk GI metadata; distribution accessibility locales."""
from PyInstaller.utils.hooks.gi import GiModuleInfo


module_info = GiModuleInfo('Atk', '1.0')
if not module_info.available:
    raise RuntimeError('Atk GIR 1.0 is required on the build host')
binaries, datas, hiddenimports = module_info.collect_typelib_data()
