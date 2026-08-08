"""Minimal ctypes binding for the X calls we need on hot paths.

XQueryPointer through ctypes is ~25us; shelling out to xdotool is ~3.2ms.
At one verify per action that difference is worth 60 lines.
"""

import ctypes
import os


class X11Error(RuntimeError):
    pass


class X11:
    def __init__(self, display=None):
        try:
            self.lib = ctypes.CDLL("libX11.so.6")
        except OSError as exc:
            raise X11Error(f"cannot load libX11.so.6: {exc}") from exc

        self.lib.XOpenDisplay.argtypes = [ctypes.c_char_p]
        self.lib.XOpenDisplay.restype = ctypes.c_void_p
        self.lib.XCloseDisplay.argtypes = [ctypes.c_void_p]
        self.lib.XCloseDisplay.restype = ctypes.c_int
        self.lib.XDefaultScreen.argtypes = [ctypes.c_void_p]
        self.lib.XDefaultScreen.restype = ctypes.c_int
        self.lib.XDefaultRootWindow.argtypes = [ctypes.c_void_p]
        self.lib.XDefaultRootWindow.restype = ctypes.c_ulong
        self.lib.XDisplayWidth.argtypes = [ctypes.c_void_p, ctypes.c_int]
        self.lib.XDisplayWidth.restype = ctypes.c_int
        self.lib.XDisplayHeight.argtypes = [ctypes.c_void_p, ctypes.c_int]
        self.lib.XDisplayHeight.restype = ctypes.c_int
        self.lib.XQueryPointer.argtypes = [
            ctypes.c_void_p,
            ctypes.c_ulong,
            ctypes.POINTER(ctypes.c_ulong),
            ctypes.POINTER(ctypes.c_ulong),
            ctypes.POINTER(ctypes.c_int),
            ctypes.POINTER(ctypes.c_int),
            ctypes.POINTER(ctypes.c_int),
            ctypes.POINTER(ctypes.c_int),
            ctypes.POINTER(ctypes.c_uint),
        ]
        self.lib.XQueryPointer.restype = ctypes.c_int

        name = (display or os.environ.get("DISPLAY") or ":0").encode()
        self.dpy = self.lib.XOpenDisplay(name)
        if not self.dpy:
            raise X11Error(f"cannot open X display {name.decode()!r}")
        self.screen = self.lib.XDefaultScreen(self.dpy)
        self.root = self.lib.XDefaultRootWindow(self.dpy)

    def screen_size(self):
        return (
            self.lib.XDisplayWidth(self.dpy, self.screen),
            self.lib.XDisplayHeight(self.dpy, self.screen),
        )

    def query_pointer(self):
        root_ret = ctypes.c_ulong()
        child_ret = ctypes.c_ulong()
        root_x = ctypes.c_int()
        root_y = ctypes.c_int()
        win_x = ctypes.c_int()
        win_y = ctypes.c_int()
        mask = ctypes.c_uint()
        ok = self.lib.XQueryPointer(
            self.dpy,
            self.root,
            ctypes.byref(root_ret),
            ctypes.byref(child_ret),
            ctypes.byref(root_x),
            ctypes.byref(root_y),
            ctypes.byref(win_x),
            ctypes.byref(win_y),
            ctypes.byref(mask),
        )
        if not ok:
            raise X11Error("XQueryPointer failed (pointer on another screen?)")
        return root_x.value, root_y.value

    def close(self):
        if getattr(self, "dpy", None):
            self.lib.XCloseDisplay(self.dpy)
            self.dpy = None
