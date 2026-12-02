"""Linux GTK3/WebKit 4.1 native-window candidate; no privileged JS bridge.

GI imports stay lazy so the browser launcher and policy tests do not need GTK.
The window accepts only its process-local root document. Imports are staged
copies; reports use the same view and origin with an explicit save dialog.
"""
from __future__ import annotations

import re
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from urllib.parse import quote, urlsplit
from .report_download import is_report_download, report_headers


def validate_origin(origin: str) -> str:
    """Require the canonical numeric loopback origin allocated by LocalServer."""
    try:
        uri = urlsplit(origin)
        port = uri.port
    except (TypeError, ValueError) as error:
        raise ValueError("Invalid native-window origin") from error
    if (uri.scheme != "http" or uri.hostname != "127.0.0.1"
            or port is None or not 1 <= port <= 65535
            or origin != f"http://127.0.0.1:{port}"
            or uri.path or uri.query or uri.fragment):
        raise ValueError("Invalid native-window origin")
    return origin


def is_root_uri(uri: str | None, origin: str) -> bool:
    try:
        parsed = urlsplit(uri or "")
        return (parsed.scheme + "://" + parsed.netloc == origin
                and parsed.path == "/" and not parsed.query)
    except ValueError:
        return False


def is_report_blob(uri: str | None, origin: str) -> bool:
    if not isinstance(uri, str) or not uri.startswith("blob:"):
        return False
    try:
        parsed = urlsplit(uri[5:])
        return (parsed.scheme + "://" + parsed.netloc == origin
                and bool(parsed.path.strip("/"))
                and not parsed.query and not parsed.fragment)
    except ValueError:
        return False


def safe_report_name(suggested: str | None) -> str:
    """Reduce a WebKit suggestion to a bounded basename and known extension."""
    name = (suggested or "").replace("\\", "/").rsplit("/", 1)[-1]
    name = re.sub(r"[^A-Za-z0-9._-]", "_", name).lstrip(".")
    stem, suffix = name.rsplit(".", 1) if "." in name else (name, "")
    if not stem or suffix.lower() not in {"json", "jsonl"}:
        raise ValueError("Unsupported report filename")
    return stem[:120] + "." + suffix.lower()


def report_mime_allowed(filename: str, mime: str | None) -> bool:
    mime = (mime or "").split(";", 1)[0].strip().lower()
    return (filename.endswith(".json") and mime == "application/json"
            or filename.endswith(".jsonl")
            and mime in {"application/json", "application/x-ndjson"})


def is_report_attachment_response(response, uri, origin):
    if not response or response.get_uri() != uri or not is_report_download(uri, origin):
        return False
    mime, attachment = report_headers(uri[len(origin):])
    headers = response.get_http_headers()
    return (response.get_status_code() == 200 and response.get_mime_type() == mime
            and headers is not None and headers.get_one("Content-Disposition") == attachment)


def require_native_container_sandbox():
    """Reject the known WebKit fallback when bubblewrap fails in a container.

    WebKit checks this marker and a basic bubblewrap invocation before silently
    disabling its sandbox. This mirrors that check, not a general attestation of
    WebKit's sandbox or other container types. Normal hosts need no probe.
    """
    if sys.platform != "linux":
        return
    try:
        try:
            Path("/run/.containerenv").stat()
        except FileNotFoundError:
            return
        subprocess.run(
            ["/usr/bin/bwrap", "--ro-bind", "/", "/", "--proc", "/proc",
             "--dev", "/dev", "--unshare-all", "/usr/bin/true"],
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL, shell=False, check=True, timeout=5,
        )
    except (OSError, subprocess.SubprocessError):
        raise RuntimeError(
            "Native desktop cannot safely start in this Linux container: "
            "the required WebKit bubblewrap sandbox is unavailable."
        ) from None


def load_native_libraries():
    require_native_container_sandbox()
    try:
        import gi

        gi.require_version("Gtk", "3.0")
        gi.require_version("WebKit2", "4.1")
        from gi.repository import GLib, Gtk, WebKit2
    except (ImportError, ValueError):
        raise RuntimeError("Native desktop requires Linux GTK 3, PyGObject and WebKit2 4.1") from None

    return GLib, Gtk, WebKit2


class NativeWindow:
    def __init__(self, origin, token, locale="en", choose_import=None,
                 choose_export=None, on_close=None, locale_getter=None):
        self.origin = validate_origin(origin)
        # Direct users must pass the same guard before creating staging data.
        self.GLib, self.Gtk, self.WebKit2 = load_native_libraries()
        self._token = token
        self.locale = "es" if locale == "es" else "en"
        self._locale_getter = locale_getter
        self._choose_import = choose_import
        self._choose_export = choose_export
        self._on_close = on_close
        self.events = []  # Sanitized tags only; never credentials or local paths.
        self._closed = False
        self._run_level = None
        self._quit_source = None
        self._dialogs = set()
        self._downloads = {}
        self._cleanup_requested = False
        self._temporary = tempfile.TemporaryDirectory(prefix="dla-native-")
        self.temporary_path = Path(self._temporary.name)
        (self.temporary_path / "imports").mkdir(mode=0o700)
        (self.temporary_path / "exports").mkdir(mode=0o700)
        try:
            Gtk, WebKit2 = self.Gtk, self.WebKit2
            if not Gtk.init_check([])[0]:
                raise RuntimeError("GTK display unavailable")
            self.context = WebKit2.WebContext.new_ephemeral()
            self.context.set_sandbox_enabled(True)
            self.view = WebKit2.WebView.new_with_context(self.context)
            settings = self.view.get_settings()
            settings.set_enable_developer_extras(False)
            settings.set_allow_file_access_from_file_urls(False)
            settings.set_allow_universal_access_from_file_urls(False)
            self.view.connect("decide-policy", self._policy)
            self.view.connect("create", self._create)
            self.view.connect("permission-request", self._permission)
            self.view.connect("run-file-chooser", self._file_chooser)
            self.view.connect("context-menu", lambda *_args: True)
            self.view.connect("web-process-terminated", self._terminated)
            self.context.connect("download-started", self._download_started)
            self.window = Gtk.Window(title="DLA")
            try:
                self.window.set_icon_from_file(str(Path(__file__).with_name("static") / "brand.svg"))
            except self.GLib.Error:
                pass
            self.window.set_default_size(1440, 940)
            self.window.add(self.view)
            self.window.connect("delete-event", self._delete)
            self.window.connect("destroy", self._destroyed)
        except BaseException:
            self._temporary.cleanup()
            raise

    def _text(self, es, en):
        locale = self.locale
        if self._locale_getter:
            try:
                current = self._locale_getter()
                if current in {"en", "es"}:
                    locale = current
            except Exception:
                pass  # An unavailable preference must not break a native dialog.
        return en if locale == "en" else es

    def show(self):
        if self._closed:
            raise RuntimeError("Native window already closed")
        self.view.load_uri(self.origin + "/#token=" + quote(self._token, safe=""))
        self.window.show_all()

    def run(self):
        if self._run_level is not None:
            raise RuntimeError("Native window event loop already running")
        self._run_level = self.Gtk.main_level() + 1
        try:
            self.show()
            if not self._closed:
                self.Gtk.main()
        finally:
            self._run_level = None
            if self._quit_source is not None:
                self.GLib.source_remove(self._quit_source)
                self._quit_source = None

    def _run_dialog(self, dialog):
        if self._closed:
            return self.Gtk.ResponseType.CANCEL
        self._dialogs.add(dialog)
        try:
            return dialog.run()
        finally:
            self._dialogs.discard(dialog)

    def _trusted(self):
        return not self._closed and is_root_uri(self.view.get_uri(), self.origin)

    def _policy(self, _view, decision, kind):
        WebKit2 = self.WebKit2
        if kind == WebKit2.PolicyDecisionType.NEW_WINDOW_ACTION:
            self.events.append("popup_denied")
            decision.ignore()
            return True
        if kind == WebKit2.PolicyDecisionType.NAVIGATION_ACTION:
            uri = decision.get_navigation_action().get_request().get_uri()
            if self._trusted() and (is_report_blob(uri, self.origin) or is_report_download(uri, self.origin)):
                # Reports may enter the download path without navigating the app.
                decision.download()
                return True
            if self._closed or not is_root_uri(uri, self.origin):
                self.events.append("navigation_denied")
                decision.ignore()
                return True
        elif kind == WebKit2.PolicyDecisionType.RESPONSE:
            response = decision.get_response()
            if self._trusted() and is_report_blob(response.get_uri(), self.origin):
                decision.download()
                return True
            if is_report_download(response.get_uri(), self.origin):
                if self._trusted() and is_report_attachment_response(response, response.get_uri(), self.origin):
                    decision.download()
                else:
                    self.events.append("response_denied")
                    decision.ignore()
                return True
            headers = response.get_http_headers()
            if (not decision.is_mime_type_supported()
                    or headers and headers.get_one("Content-Disposition")):
                self.events.append("response_denied")
                decision.ignore()
                return True
        return False

    def _create(self, *_args):
        self.events.append("popup_denied")
        return None

    def _permission(self, _view, request):
        if self._trusted() and isinstance(request, self.WebKit2.ClipboardPermissionRequest):
            Gtk = self.Gtk
            dialog = Gtk.MessageDialog(
                transient_for=self.window, modal=True,
                message_type=Gtk.MessageType.QUESTION, buttons=Gtk.ButtonsType.NONE,
                text=self._text("¿Permitir que DLA lea el portapapeles?",
                                "Allow DLA to read the clipboard?"))
            dialog.add_button(self._text("Denegar", "Deny"), Gtk.ResponseType.CANCEL)
            dialog.add_button(self._text("Permitir", "Allow"), Gtk.ResponseType.OK)
            try:
                allowed = self._run_dialog(dialog) == Gtk.ResponseType.OK and self._trusted()
            finally:
                dialog.destroy()
            if allowed:
                request.allow()
                self.events.append("clipboard_allowed")
                return True
        request.deny()
        self.events.append("permission_denied")
        return True

    def _choose_file(self, save=False, filename=None):
        Gtk = self.Gtk
        dialog = Gtk.FileChooserDialog(
            title=self._text("Guardar informe" if save else "Importar enlaces",
                             "Save report" if save else "Import links"),
            transient_for=self.window, modal=True,
            action=Gtk.FileChooserAction.SAVE if save else Gtk.FileChooserAction.OPEN)
        dialog.add_buttons(self._text("Cancelar", "Cancel"), Gtk.ResponseType.CANCEL,
                           self._text("Guardar" if save else "Abrir", "Save" if save else "Open"),
                           Gtk.ResponseType.OK)
        dialog.set_select_multiple(False)
        dialog.set_local_only(True)
        if save:
            dialog.set_current_name(filename)
            # Publication refuses existing targets rather than overwriting them.
            dialog.set_do_overwrite_confirmation(False)
        else:
            file_filter = Gtk.FileFilter()
            file_filter.set_name(self._text("Archivos de enlaces (*.txt)", "Link files (*.txt)"))
            file_filter.add_pattern("*.txt")
            dialog.add_filter(file_filter)
        try:
            return Path(dialog.get_filename()) if self._run_dialog(dialog) == Gtk.ResponseType.OK else None
        finally:
            dialog.destroy()

    def _error(self, importing=False):
        if self._closed:
            return
        Gtk = self.Gtk
        message = (self._text("No se pudo importar el archivo. Elige un archivo de texto UTF-8 válido de hasta 64 KiB.",
                              "Could not import the file. Choose a valid UTF-8 text file up to 64 KiB.")
                   if importing else
                   self._text("No se pudo guardar el informe. Elige un nombre nuevo en una carpeta con permiso de escritura.",
                              "Could not save the report. Choose a new filename in a writable folder."))
        dialog = Gtk.MessageDialog(transient_for=self.window, modal=True,
                                   message_type=Gtk.MessageType.ERROR,
                                   buttons=Gtk.ButtonsType.CLOSE, text=message)
        try:
            self._run_dialog(dialog)
        finally:
            dialog.destroy()

    def _file_chooser(self, _view, request):
        if not self._trusted() or request.get_select_multiple():
            self.events.append("import_denied")
            request.cancel()
            return True
        try:
            source = self._choose_import() if self._choose_import else self._choose_file()
            if source is None or not self._trusted():
                request.cancel()
                self.events.append("import_cancelled")
                return True
            from .desktop_files import import_link_file

            staged = import_link_file(Path(source), self.temporary_path / "imports")
            staged.chmod(0o400)
            request.select_files([str(staged)])
            self.events.append("import_selected")
        except Exception:
            request.cancel()
            self.events.append("import_failed")
            self._error(importing=True)
        return True

    def _download_started(self, _context, download):
        uri = download.get_request().get_uri()
        if (not self._trusted() or download.get_web_view() != self.view
                or not (is_report_blob(uri, self.origin) or is_report_download(uri, self.origin))):
            self.events.append("download_denied")
            download.cancel()
            return
        self._downloads[download] = {"failed": False, "notify_failure": False,
                                     "temporary": None, "target": None, "request_uri": uri}
        download.set_allow_overwrite(False)
        download.connect("decide-destination", self._destination)
        download.connect("failed", self._download_failed)
        download.connect("finished", self._download_finished)

    def _destination(self, download, suggested):
        state = self._downloads[download]
        try:
            name = safe_report_name(suggested)
            response = download.get_response()
            if not self._trusted() or not response or not report_mime_allowed(name, response.get_mime_type()):
                raise ValueError("Unsupported report")
            uri = state["request_uri"]
            allowed = (is_report_attachment_response(response, uri, self.origin) if is_report_download(uri, self.origin)
                       else is_report_blob(response.get_uri(), self.origin))
            if not allowed:
                raise ValueError("Unsupported report")
            chosen = self._choose_export(name) if self._choose_export else self._choose_file(True, name)
            if chosen is None or not self._trusted():
                state["failed"] = True
                self.events.append("export_cancelled")
                download.cancel()
                return True
            target = Path(chosen)
            if target.suffix.lower() != Path(name).suffix:
                raise ValueError("Report extension changed")
            # A unique private path prevents collisions between concurrent reports.
            import secrets

            temporary = self.temporary_path / "exports" / (secrets.token_hex(16) + Path(name).suffix)
            state.update(temporary=temporary, target=target)
            download.set_destination(temporary.as_uri())
            self.events.append("export_started")
        except Exception:
            state["failed"] = True
            download.cancel()
            self.events.append("export_denied")
            self._error()
        return True

    def _download_failed(self, download, _error):
        state = self._downloads.get(download)
        if state:
            state["notify_failure"] = not state["failed"] and not self._closed
            state["failed"] = True
        self.events.append("export_failed")

    def _download_finished(self, download):
        state = self._downloads.pop(download, None)
        if not state:
            return
        try:
            if state["notify_failure"]:
                self._error()
            if not self._closed and not state["failed"] and state["temporary"] and state["target"]:
                from .desktop_files import publish_report

                publish_report(state["temporary"], state["target"])
                self.events.append("export_finished")
        except Exception:
            self.events.append("export_failed")
            self._error()
        finally:
            if state["temporary"]:
                state["temporary"].unlink(missing_ok=True)
            self._cleanup_if_idle()

    def _delete(self, *_args):
        self.close()
        return True

    def _destroyed(self, *_args):
        self.close()

    def _terminated(self, *_args):
        self.events.append("web_process_terminated")
        self.close()

    def close(self):
        if self._closed:
            return
        self._closed = True
        self.view.stop_loading()
        for download in list(self._downloads):
            download.cancel()
        for dialog in list(self._dialogs):
            dialog.response(self.Gtk.ResponseType.CANCEL)
            dialog.destroy()
        self.window.destroy()
        self.events.append("window_closed")
        if self._quit_owned_loop():
            self._quit_source = self.GLib.timeout_add(10, self._quit_owned_loop)
        if self._on_close:
            self._on_close()

    def _quit_owned_loop(self):
        """Wait through nested loops without quitting another owner's loop."""
        level = self.Gtk.main_level()
        if self._run_level is not None and level > self._run_level:
            return True
        self._quit_source = None
        if self._run_level is not None and level == self._run_level:
            self.Gtk.main_quit()
        return False

    def _cleanup_if_idle(self):
        if self._cleanup_requested and not self._downloads:
            self._temporary.cleanup()

    def cleanup(self):
        """Cancel transfers and delete staging only after WebKit stops writing."""
        self.close()
        self._cleanup_requested = True
        context = self.GLib.MainContext.default()
        deadline = time.monotonic() + 2
        while self._downloads and time.monotonic() < deadline:
            if context.pending():
                context.iteration(False)
            else:
                time.sleep(0.01)
        self._cleanup_if_idle()
        return not self._downloads
