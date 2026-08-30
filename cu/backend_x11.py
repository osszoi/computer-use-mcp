"""X11 backend: Xorg with an EWMH window manager (GNOME on Ubuntu).

Geometry comes from `xwininfo` only. Both `xdotool getwindowgeometry` and
`wmctrl -lG` add a window's offset-within-frame to an already-absolute
coordinate -- measured live, they report 1812,700 where xwininfo correctly
reports 1800,644 with a relative offset of 12,56. The wrong numbers look
entirely plausible, so the bug presents as bad aim rather than as a geometry
error.
"""

import os
import re
import shutil
import subprocess
import time

from .backend import BackendError
from .x11 import X11

GEOM_KEYS = (
    ("Absolute upper-left X:", "x"),
    ("Absolute upper-left Y:", "y"),
    ("Width:", "w"),
    ("Height:", "h"),
)

WM_CLASS_RE = re.compile(r"WM_CLASS\(STRING\) = (.*)")
# MULTILINE matters: without it `$` only matches at end of the whole xprop
# output, so every title silently comes back empty.
NAME_RE = re.compile(r'_NET_WM_NAME\(UTF8_STRING\) = "(.*)"\s*$', re.MULTILINE)
WM_NAME_RE = re.compile(r'^WM_NAME\((?:UTF8_)?STRING\) = "(.*)"\s*$', re.MULTILINE)
PID_RE = re.compile(r"_NET_WM_PID\(CARDINAL\) = (\d+)")
DESKTOP_RE = re.compile(r"_NET_WM_DESKTOP\(CARDINAL\) = (\d+)")
EXTENTS_RE = re.compile(r"_GTK_FRAME_EXTENTS\(CARDINAL\) = (\d+), (\d+), (\d+), (\d+)")

# Frame windows the window manager owns. They shadow their real client at
# nearly the same rect, so leaving them in shows every app twice.
FRAME_CLASSES = {"mutter-x11-frames", "xfwm4", "Marco", "kwin"}

# X must process the MappingNotify before the remapped key is tapped, or the
# character is silently dropped. Measured: the first character of a Unicode run
# went missing without this.
REMAP_SETTLE = 0.03


def _run(cmd, timeout=5):
    try:
        out = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
    except (OSError, subprocess.SubprocessError):
        return ""
    return out.stdout if out.returncode == 0 else ""


def _xwininfo(wid):
    out = _run(["xwininfo", "-id", str(wid)])
    vals = {}
    for key, name in GEOM_KEYS:
        for line in out.splitlines():
            if key in line:
                try:
                    vals[name] = int(line.split(":")[1].strip())
                except (ValueError, IndexError):
                    return None
                break
    if len(vals) != 4:
        return None
    vals["viewable"] = "IsViewable" in out
    return vals


def _xprops(wid):
    out = _run([
        "xprop", "-id", str(wid),
        "WM_CLASS", "_NET_WM_NAME", "WM_NAME", "_NET_WM_PID",
        "_NET_WM_DESKTOP", "_GTK_FRAME_EXTENTS",
    ])
    props = {"wm_class": "", "title": "", "pid": None, "desktop": None,
             "gtk_extents": None}
    m = WM_CLASS_RE.search(out)
    if m:
        parts = re.findall(r'"([^"]*)"', m.group(1))
        props["wm_class"] = parts[-1] if parts else ""
    m = NAME_RE.search(out) or WM_NAME_RE.search(out)
    if m:
        props["title"] = m.group(1)
    m = PID_RE.search(out)
    if m:
        props["pid"] = int(m.group(1))
    m = DESKTOP_RE.search(out)
    if m:
        props["desktop"] = int(m.group(1))
    m = EXTENTS_RE.search(out)
    if m:
        props["gtk_extents"] = tuple(int(g) for g in m.groups())
    return props


def _stacking_order():
    """_NET_CLIENT_LIST_STACKING, bottom to top.

    xprop formats window lists with '#', not '=':
        _NET_CLIENT_LIST_STACKING(WINDOW): window id # 0x3a0000b, 0x2c002ed
    """
    out = _run(["xprop", "-root", "_NET_CLIENT_LIST_STACKING"])
    if "#" in out:
        body = out.split("#", 1)[1]
    elif "=" in out:
        body = out.split("=", 1)[1]
    else:
        return []
    return [int(t, 16) for t in re.findall(r"0x[0-9a-fA-F]+", body)]


class X11Backend:
    name = "x11"

    def __init__(self):
        self.x = X11()
        self.display = os.environ.get("DISPLAY") or ":0"

    def close(self):
        self.x.close()

    def screen_size(self):
        return self.x.screen_size()

    def cursor(self):
        return self.x.query_pointer()

    # --- devices ---

    def input_device_names(self):
        return _run(["xinput", "list", "--name-only"]).splitlines()

    def device_name_matches(self, ours, shown):
        return ours == shown

    def pin_pointer_config(self, shown):
        """gnome-settings-daemon pushes the user's mouse preferences onto every
        new pointer. Looked up by name because property ids are not stable."""
        applied = {}
        for prop in ("libinput Left Handed Enabled", "libinput Natural Scrolling Enabled"):
            try:
                subprocess.run(
                    ["xinput", "set-prop", shown, prop, "0"],
                    capture_output=True, timeout=5, check=False,
                )
                applied[prop] = True
            except (OSError, subprocess.SubprocessError):
                applied[prop] = False
        return applied

    # --- capture ---

    def grab(self, x, y, w, h, scale_to=None):
        if shutil.which("ffmpeg") is None:
            raise BackendError("ffmpeg not found; it is the X11 capture backend")
        cmd = [
            "ffmpeg", "-loglevel", "error",
            "-f", "x11grab",
            "-draw_mouse", "1",
            "-video_size", f"{w}x{h}",
            "-i", f"{self.display}+{x},{y}",
            "-frames:v", "1",
        ]
        if scale_to:
            cmd += ["-vf", f"scale={scale_to[0]}:{scale_to[1]}:flags=lanczos"]
        cmd += ["-f", "image2", "-c:v", "png", "-"]
        proc = subprocess.run(cmd, capture_output=True, timeout=20)
        if proc.returncode != 0 or not proc.stdout:
            raise BackendError(
                f"ffmpeg x11grab failed: {proc.stderr.decode(errors='replace').strip()[:300]}"
            )
        return proc.stdout

    # --- windows ---

    def active_window_id(self):
        """_NET_ACTIVE_WINDOW, not a scan for _NET_WM_STATE_FOCUSED.

        Multiple windows report FOCUSED simultaneously -- one per workspace.
        """
        out = _run(["xprop", "-root", "_NET_ACTIVE_WINDOW"])
        m = re.search(r"(0x[0-9a-fA-F]+|\d+)\s*$", out.strip())
        if not m:
            return None
        token = m.group(1)
        try:
            return int(token, 16) if token.startswith("0x") else int(token)
        except ValueError:
            return None

    def activate(self, wid):
        subprocess.run(
            ["xdotool", "windowactivate", "--sync", str(int(wid))],
            capture_output=True, timeout=4, check=False,
        )

    def window_props(self, wid):
        return _xprops(wid)

    def current_desktop(self):
        out = _run(["xprop", "-root", "_NET_CURRENT_DESKTOP"])
        m = re.search(r"=\s*(\d+)", out)
        return int(m.group(1)) if m else None

    def work_area(self):
        out = _run(["xprop", "-root", "_NET_WORKAREA"])
        nums = [int(n) for n in re.findall(r"\d+", out.split("=", 1)[-1])] if "=" in out else []
        return tuple(nums[:4]) if len(nums) >= 4 else None

    def monitors(self):
        out = _run(["xrandr", "--listmonitors"])
        found = []
        for line in out.splitlines()[1:]:
            parts = line.split()
            if len(parts) >= 4:
                found.append({"name": parts[-1], "geometry": parts[-2]})
        return found

    def list_windows(self, only_visible=True):
        ids = _run(["xdotool", "search", "--onlyvisible", "--name", ".*"]).split()
        if not ids:
            ids = _run(["xdotool", "search", "--name", ".*"]).split()

        desktop_now = self.current_desktop()
        active = self.active_window_id()
        rank = {wid: i for i, wid in enumerate(_stacking_order())}
        seen = set()
        windows = []

        for wid_s in ids:
            try:
                wid = int(wid_s)
            except ValueError:
                continue
            if wid in seen:
                continue
            seen.add(wid)

            geom = _xwininfo(wid)
            if geom is None:
                continue
            if only_visible and not geom["viewable"]:
                continue
            # xdotool matches plenty of tiny helper and icon windows
            if geom["w"] < 40 or geom["h"] < 40:
                continue

            props = _xprops(wid)
            # Applications always set WM_CLASS; window-manager internals (mutter's
            # full-screen guard window, for one) generally do not.
            if not props["wm_class"] or props["wm_class"] in FRAME_CLASSES:
                continue

            rect = [geom["x"], geom["y"], geom["w"], geom["h"]]
            shadow = props["gtk_extents"]
            if shadow:
                # Chrome-class windows carry invisible resize shadow; clicks computed
                # from the raw rect land in it and pass through to whatever is behind.
                left, right, top, bottom = shadow
                rect = [
                    rect[0] + left,
                    rect[1] + top,
                    rect[2] - left - right,
                    rect[3] - top - bottom,
                ]

            windows.append({
                "id": wid,
                "hex": f"0x{wid:x}",
                "title": props["title"],
                "wm_class": props["wm_class"],
                "pid": props["pid"],
                "desktop": props["desktop"],
                "rect": rect,
                "on_current_desktop": props["desktop"] in (None, 0xFFFFFFFF, desktop_now),
                "active": wid == active,
                "has_shadow": bool(shadow),
                "z": rank.get(wid, -1),
            })
        return windows

    def float_window(self, wid, x, y):
        return  # X11 test windows already honour -geometry

    # --- keyboard ---

    def xkb_rule_names(self):
        """_XKB_RULES_NAMES off the root window: rules, model, layout, variant, options."""
        out = _run(["xprop", "-root", "_XKB_RULES_NAMES"])
        if "=" not in out:
            return None
        parts = re.findall(r'"([^"]*)"', out.split("=", 1)[1])
        if len(parts) < 5:
            parts += [""] * (5 - len(parts))
        return tuple(parts[:5])

    def spare_keycodes(self):
        """X keycodes currently bound to nothing.

        Read before use: xdotool's own Unicode path and IBus mutate this same pool,
        and clobbering a live mapping would break someone else's tool.
        """
        out = _run(["xmodmap", "-pke"], timeout=10)
        spare = []
        for line in out.splitlines():
            m = re.match(r"keycode\s+(\d+)\s*=\s*(.*)$", line)
            if m and not m.group(2).strip():
                kc = int(m.group(1))
                if 9 <= kc <= 255 and kc - 8 <= 247:
                    spare.append(kc)
        return spare

    def type_foreign(self, keyboard, text):
        """Bind a spare X keycode to each character, tap it, put it back."""
        from . import _uapi as u

        for ch in text:
            spare = self.spare_keycodes()
            if not spare:
                raise BackendError(
                    f"cannot type {ch!r}: the layout has no key for it and no spare "
                    "X keycode is free to borrow"
                )
            kc = spare[0]
            keysym = f"U{ord(ch):04X}"
            try:
                subprocess.run(
                    ["xmodmap", "-e", f"keycode {kc} = {keysym}"],
                    capture_output=True, timeout=10, check=False,
                )
                time.sleep(REMAP_SETTLE)
                keyboard.session.keyboard.emit_batches(
                    [[(u.EV_KEY, kc - 8, 1)], [(u.EV_KEY, kc - 8, 0)]]
                )
                time.sleep(REMAP_SETTLE)
            finally:
                subprocess.run(
                    ["xmodmap", "-e", f"keycode {kc} = NoSymbol"],
                    capture_output=True, timeout=10, check=False,
                )

    # --- session ---

    def screen_locked(self):
        try:
            out = subprocess.run(
                ["gdbus", "call", "--session",
                 "--dest", "org.gnome.ScreenSaver",
                 "--object-path", "/org/gnome/ScreenSaver",
                 "--method", "org.gnome.ScreenSaver.GetActive"],
                capture_output=True, text=True, timeout=3,
            )
        except (OSError, subprocess.SubprocessError) as exc:
            raise BackendError(f"lock query failed: {exc}") from exc
        return "true" in out.stdout.lower()
