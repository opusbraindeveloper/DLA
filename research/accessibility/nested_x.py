"""Owned Xephyr server lifecycle; never send input to the host display."""
import ctypes
import os
import secrets
import select
import struct
import subprocess
from pathlib import Path


class NestedXServer:
    def __init__(self, private_directory, log_path, host_env=None):
        self.private = Path(private_directory)
        self.log_path = Path(log_path)
        self.host_env = dict(host_env or os.environ)
        self.process = None
        self.log = None
        self.display = None
        self.env = None
        self.socket_removed = None

    def _authority(self, number):
        # X servers load the cookie bytes; clients additionally match display.
        fields = (b"",number.encode(),b"MIT-MAGIC-COOKIE-1",self.cookie)
        payload = struct.pack(">H",65535) + b"".join(struct.pack(">H",len(value)) + value for value in fields)
        self.auth.write_bytes(payload)
        self.auth.chmod(0o600)

    def __enter__(self):
        self.cookie = secrets.token_bytes(16)
        self.auth = self.private / "nested.Xauthority"
        self._authority("0")
        read_fd, write_fd = os.pipe()
        self.log = self.log_path.open("w")
        try:
            self.process = subprocess.Popen(["/usr/bin/Xephyr","-displayfd",str(write_fd),
                "-screen","1440x940","-nolisten","tcp","-noreset","-no-host-grab",
                "-auth",str(self.auth),"-title","DLA isolated nested test server"],
                env=self.host_env,pass_fds=(write_fd,),stdout=self.log,stderr=self.log)
            os.close(write_fd)
            write_fd = None
            if not select.select([read_fd],[],[],10)[0]:
                raise RuntimeError("Xephyr did not announce a private display within 10s")
            number = os.read(read_fd,64).decode().strip()
            if not number.isdigit():
                raise RuntimeError("Xephyr private display announcement failed")
            self.display = ":" + number
            if self.display == self.host_env.get("DISPLAY",":0"):
                raise RuntimeError("Refusing a nested display matching the host")
            self._authority(number)
            self.env = dict(self.host_env,DISPLAY=self.display,XAUTHORITY=str(self.auth),
                            GDK_BACKEND="x11",DLA_PROBE_NESTED_DISPLAY=self.display)
            return self
        except Exception:
            self.__exit__(None,None,None)
            raise
        finally:
            os.close(read_fd)
            if write_fd is not None:
                os.close(write_fd)

    def __exit__(self, *_):
        if self.process is not None and self.process.poll() is None:
            self.process.terminate()
            try:
                self.process.wait(timeout=4)
            except subprocess.TimeoutExpired:
                self.process.kill()
                self.process.wait()
        if self.log:
            self.log.close()
        if self.display:
            self.socket_removed = not Path("/tmp/.X11-unix/X" + self.display[1:]).exists()


def focus_owned_nested_window(xid):
    """Caller supplies its own GTK window XID; reject host display unconditionally."""
    display = os.environ.get("DISPLAY")
    if not display or display == ":0" or display != os.environ.get("DLA_PROBE_NESTED_DISPLAY"):
        raise RuntimeError("Direct X focus is restricted to the owned nested display")
    x11 = ctypes.CDLL("libX11.so.6")
    x11.XOpenDisplay.argtypes = [ctypes.c_char_p]
    x11.XOpenDisplay.restype = ctypes.c_void_p
    x11.XSetInputFocus.argtypes = [ctypes.c_void_p,ctypes.c_ulong,ctypes.c_int,ctypes.c_ulong]
    x11.XSync.argtypes = [ctypes.c_void_p,ctypes.c_int]
    x11.XCloseDisplay.argtypes = [ctypes.c_void_p]
    connection = x11.XOpenDisplay(display.encode())
    if not connection:
        raise RuntimeError("Could not authenticate to owned nested display")
    try:
        x11.XSetInputFocus(connection,int(xid),1,0)
        x11.XSync(connection,0)
    finally:
        x11.XCloseDisplay(connection)


def press_nested_key(keysym_name, modifiers=()):
    """Generate native key events only inside the explicitly owned server."""
    display = os.environ.get("DISPLAY")
    if not display or display == ":0" or display != os.environ.get("DLA_PROBE_NESTED_DISPLAY"):
        raise RuntimeError("Native test keys are restricted to the owned nested display")
    x11 = ctypes.CDLL("libX11.so.6")
    xtst = ctypes.CDLL("libXtst.so.6")
    x11.XOpenDisplay.argtypes = [ctypes.c_char_p]
    x11.XOpenDisplay.restype = ctypes.c_void_p
    x11.XStringToKeysym.argtypes = [ctypes.c_char_p]
    x11.XStringToKeysym.restype = ctypes.c_ulong
    x11.XKeysymToKeycode.argtypes = [ctypes.c_void_p,ctypes.c_ulong]
    x11.XKeysymToKeycode.restype = ctypes.c_uint
    x11.XSync.argtypes = [ctypes.c_void_p,ctypes.c_int]
    x11.XCloseDisplay.argtypes = [ctypes.c_void_p]
    xtst.XTestFakeKeyEvent.argtypes = [ctypes.c_void_p,ctypes.c_uint,ctypes.c_int,ctypes.c_ulong]
    connection = x11.XOpenDisplay(display.encode())
    if not connection:
        raise RuntimeError("Could not authenticate to owned nested display")
    pressed = []
    try:
        for name in (*modifiers,keysym_name):
            code = x11.XKeysymToKeycode(connection,x11.XStringToKeysym(name.encode()))
            if not code:
                raise ValueError("Unknown nested test keysym: " + name)
            xtst.XTestFakeKeyEvent(connection,code,1,0)
            pressed.append(code)
        for code in reversed(pressed):
            xtst.XTestFakeKeyEvent(connection,code,0,0)
        pressed.clear()
        x11.XSync(connection,0)
    finally:
        for code in reversed(pressed):
            xtst.XTestFakeKeyEvent(connection,code,0,0)
        x11.XSync(connection,0)
        x11.XCloseDisplay(connection)
