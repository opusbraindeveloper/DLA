"""Original DLA hook: expose the dynamically provided WebKit2 GI namespace."""


def pre_safe_import_module(api):
    api.add_runtime_module(api.module_name)
