"""Frozen desktop entry; the source maintenance CLI remains separate."""
import os
import sys


def use_distribution_resources():
    """Undo PyInstaller GI resource redirects for this distro-runtime build.

    Native GTK/GLib libraries and their data remain distribution dependencies.
    Keep bundled GI_TYPELIB_PATH and the system fallback in XDG_DATA_DIRS.
    Only unset values pointing inside this frozen bundle, not arbitrary user
    settings when this launcher is run from source.
    """
    if not getattr(sys, 'frozen', False):
        return
    bundle = os.path.realpath(sys._MEIPASS)
    for name in ('GTK_DATA_PREFIX', 'GTK_EXE_PREFIX', 'GTK_PATH',
                 'PANGO_LIBDIR', 'PANGO_SYSCONFDIR', 'GIO_MODULE_DIR',
                 'GDK_PIXBUF_MODULE_FILE'):
        value = os.environ.get(name, '')
        if value and (value == bundle or value.startswith(bundle + os.sep)):
            os.environ.pop(name, None)


use_distribution_resources()

if __name__ == "__main__":
    arguments = sys.argv[1:]
    if arguments[:1] == ['--media-exec-guard']:
        from drive_downloader.media_exec_guard import main
        raise SystemExit(main(arguments[1:]))
    if arguments == ['--media-manifest-worker']:
        from drive_downloader.media_manifest_worker import main
        raise SystemExit(main())
    if arguments == ['--media-dash-fetch-worker']:
        from drive_downloader.media_dash_fetch_worker import main
        raise SystemExit(main())
    if arguments[:1] == ['--media-worker']:
        from drive_downloader.media_worker import main
        raise SystemExit(main(arguments[1:]))
    from drive_downloader.__main__ import main
    if arguments[:1] in (["desktop"], ["serve"], ["--gallery-render-worker"]):
        raise SystemExit(main(arguments))
    raise SystemExit(main(["desktop", *arguments]))
