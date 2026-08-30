"""Which display server we are talking to.

The driver itself is a kernel device and does not care. Everything around it
does: where the cursor is, what windows exist, what the keymap is, how to grab
pixels. Those live behind one interface with two implementations, picked from
the environment at startup.

    HYPRLAND_INSTANCE_SIGNATURE set  -> hyprland   (Omarchy, any Hyprland session)
    otherwise                        -> x11        (Ubuntu/GNOME on Xorg)
    CU_BACKEND=x11|hyprland          -> forced

A Wayland session that is not Hyprland is refused rather than half-served
through XWayland, where native windows are invisible and focus reads as 0x0.

A backend provides:

    screen_size() -> (w, h)                cursor() -> (x, y)         close()
    input_device_names() -> [str]          names as the display server shows them
    device_name_matches(ours, shown)       kernel name vs display-server name
    pin_pointer_config(shown) -> dict      force left-handed / natural scroll off
    grab(x, y, w, h, scale_to) -> png      raises BackendError
    list_windows(only_visible) -> [dict]   see windows.py for the dict contract
    window_props(wid) -> dict              wm_class, title, pid, desktop, gtk_extents
    active_window_id() -> int | None       activate(wid)
    current_desktop()  work_area()  monitors()
    xkb_rule_names() -> (rules, model, layout, variant, options) | None
    type_foreign(keyboard, text)           characters the layout cannot produce
    screen_locked() -> bool
"""

import os


class BackendError(RuntimeError):
    pass


_current = None


def detect_name():
    forced = os.environ.get("CU_BACKEND")
    if forced:
        return forced.strip().lower()
    if os.environ.get("HYPRLAND_INSTANCE_SIGNATURE"):
        return "hyprland"
    if os.environ.get("WAYLAND_DISPLAY"):
        raise BackendError(
            "this is a Wayland session but not Hyprland; only X11 and Hyprland are "
            "supported (set CU_BACKEND=x11 to force the XWayland view, which sees "
            "X clients only)"
        )
    return "x11"


def get():
    global _current
    if _current is None:
        name = detect_name()
        if name == "hyprland":
            from .backend_hypr import HyprlandBackend as cls
        elif name == "x11":
            from .backend_x11 import X11Backend as cls
        else:
            raise BackendError(f"unknown backend {name!r}; use x11 or hyprland")
        _current = cls()
    return _current


def shutdown():
    global _current
    if _current is not None:
        try:
            _current.close()
        finally:
            _current = None
