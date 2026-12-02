"""Bounded actual-GTK lifecycle check; no engine, credentials or user files.

Run explicitly with system Python: /usr/bin/python3 tests/native_modal.py.
An eight-second watchdog makes a regressed nested-loop hang fail the process.
"""
import json
import os
from pathlib import Path
import sys
import threading
import time

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from drive_downloader.desktop import NativeWindow


def main():
    watchdog = threading.Timer(8, lambda: os._exit(124))
    watchdog.daemon = True
    watchdog.start()
    results = {}
    callbacks = []

    def blank_window(**kwargs):
        native = NativeWindow("http://127.0.0.1:9", "fixture", **kwargs)
        # These lifecycle tests need a real toolkit and modal, not a server.
        native.show = native.window.show_all
        return native

    window = blank_window(on_close=lambda: callbacks.append("closed"))
    GLib, Gtk = window.GLib, window.Gtk
    started = time.monotonic()

    def modal():
        window._error()
        results["dialog_returned"] = True
        return False

    def close_modal():
        results["dialog_active_at_close"] = bool(window._dialogs)
        window.close()
        return False

    GLib.idle_add(modal)
    GLib.timeout_add(100, close_modal)
    window.run()
    window.cleanup()
    results["modal_close_returned"] = time.monotonic() - started < 3
    results["modal_callbacks_once"] = callbacks == ["closed"]
    results["modal_temporary_removed"] = not window.temporary_path.exists()

    # An embedded .show() does not own the caller's Gtk.main().
    embedded = blank_window()
    embedded.show()

    def close_embedded():
        embedded.close()
        return False

    def embedding_continued():
        results["embedding_loop_preserved"] = True
        Gtk.main_quit()
        return False

    GLib.idle_add(close_embedded)
    continuation = GLib.timeout_add(100, embedding_continued)
    Gtk.main()
    if not results.get("embedding_loop_preserved"):
        GLib.source_remove(continuation)
    embedded.cleanup()

    # Closing while another Gtk.main() is nested must wait for its owner.
    nested = blank_window()

    def foreign_loop():
        foreign_level = Gtk.main_level() + 1

        def close_nested():
            nested.close()
            return False

        def finish_foreign():
            results["foreign_loop_preserved"] = Gtk.main_level() == foreign_level
            Gtk.main_quit()
            return False

        GLib.timeout_add(50, close_nested)
        GLib.timeout_add(100, finish_foreign)
        Gtk.main()
        results["foreign_loop_returned"] = True
        return False

    GLib.idle_add(foreign_loop)
    nested.run()
    nested.cleanup()
    results["owned_loop_returned_after_foreign"] = Gtk.main_level() == 0
    watchdog.cancel()
    passed = len(results) == 9 and all(results.values())
    evidence = {"passed": passed, "checks": results}
    (Path(__file__).resolve().parents[1] / "research/desktop-poc/native-modal-result.json").write_text(json.dumps(evidence, indent=2) + "\n")
    print(json.dumps(evidence))
    return 0 if passed else 1


if __name__ == "__main__":
    raise SystemExit(main())
