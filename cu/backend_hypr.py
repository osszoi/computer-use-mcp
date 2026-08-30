"""Hyprland backend: everything through the compositor's IPC socket.

Talking to the socket directly costs ~0.02ms per query; spawning `hyprctl` costs
~4ms. At one cursor verify per action the raw socket is worth the 30 lines.

Absolute pointer motion maps to the whole monitor layout with no acceleration
(verified pixel-exact on a 5120x1440 layout). Capture is `grim`; there is no
per-window keycode remapping on Wayland, so characters the layout cannot type
go through the clipboard and a real ctrl+v keystroke.
"""

import json
import os
import shutil
import socket
import subprocess
import time

from .backend import BackendError

EMPTY = "[[EMPTY]]"

# wl-copy forks a background process to serve the selection; give it a moment
# before the paste chord asks for it. Then let the app finish reading before the
# previous clipboard is put back.
CLIPBOARD_SETTLE = 0.05
PASTE_SETTLE = 0.25


def slug(name):
    """Hyprland's internal device name: lowercase, separators become dashes.

    'HP, Inc HyperX QuadCast S' -> 'hp--inc-hyperx-quadcast-s'. Duplicates get a
    numeric suffix ('logitech-m720-triathlon-1'), which is exactly what happens
    when a virtual device borrows a real one's name.
    """
    out = []
    for ch in name.lower():
        out.append("-" if ch in " ,\n" else ch)
    return "".join(out)


def lua_str(s):
    return '"' + s.replace("\\", "\\\\").replace('"', '\\"') + '"'


class HyprIPC:
    def __init__(self):
        sig = os.environ.get("HYPRLAND_INSTANCE_SIGNATURE")
        if not sig:
            raise BackendError("HYPRLAND_INSTANCE_SIGNATURE is not set; not a Hyprland session")
        runtime = os.environ.get("XDG_RUNTIME_DIR") or f"/run/user/{os.getuid()}"
        self.path = os.path.join(runtime, "hypr", sig, ".socket.sock")

    def request(self, cmd, timeout=5.0):
        s = socket.socket(socket.AF_UNIX)
        s.settimeout(timeout)
        try:
            s.connect(self.path)
            s.sendall(cmd.encode())
            chunks = []
            while True:
                chunk = s.recv(65536)
                if not chunk:
                    break
                chunks.append(chunk)
        except OSError as exc:
            raise BackendError(f"hyprland ipc {cmd.split()[0]!r} failed: {exc}") from exc
        finally:
            s.close()
        return b"".join(chunks).decode(errors="replace")

    def json(self, cmd):
        out = self.request("j/" + cmd)
        try:
            return json.loads(out)
        except ValueError as exc:
            raise BackendError(f"hyprland ipc {cmd!r}: not json: {out[:200]!r}") from exc

    def dispatch(self, lua, legacy=None):
        """Hyprland >= 0.56 evaluates dispatch arguments as Lua
        (`hl.dsp.focus({ window = ... })`); older releases take the classic
        `focuswindow address:...` string. Try the Lua form, fall back to the
        legacy one when given, and treat anything but `ok` as failure -- an
        unknown window comes back as a warning, not an error.
        """
        out = self.request("dispatch " + lua).strip()
        if out == "ok":
            return out
        if legacy is not None:
            out2 = self.request("dispatch " + legacy).strip()
            if out2 == "ok":
                return out2
        raise BackendError(f"dispatch {lua!r}: {out[:200]}")

    def eval(self, lua):
        out = self.request("eval " + lua).strip()
        if out != "ok":
            raise BackendError(f"eval failed: {out[:200]}")
        return out


class HyprlandBackend:
    name = "hyprland"

    def __init__(self):
        self.ipc = HyprIPC()
        if shutil.which("grim") is None:
            raise BackendError("grim not found; it is the Wayland capture backend")
        self.ipc.request("version")

    def close(self):
        pass

    # --- screen ---

    @staticmethod
    def _logical(mon):
        w, h = mon["width"], mon["height"]
        if mon.get("transform", 0) % 2:
            w, h = h, w
        scale = mon.get("scale") or 1.0
        return int(round(w / scale)), int(round(h / scale))

    def _monitors(self):
        mons = self.ipc.json("monitors")
        if not mons:
            raise BackendError("hyprland reports no monitors")
        return mons

    def _focused_monitor(self, mons=None):
        mons = mons or self._monitors()
        return next((m for m in mons if m.get("focused")), mons[0])

    def screen_size(self):
        right = bottom = 0
        for m in self._monitors():
            lw, lh = self._logical(m)
            right = max(right, m["x"] + lw)
            bottom = max(bottom, m["y"] + lh)
        return right, bottom

    def cursor(self):
        out = self.ipc.request("cursorpos").strip()
        try:
            x, y = out.split(",")
            return int(float(x)), int(float(y))
        except ValueError as exc:
            raise BackendError(f"cursorpos returned {out!r}") from exc

    # --- devices ---

    def input_device_names(self):
        d = self.ipc.json("devices")
        return ([m["name"] for m in d.get("mice", [])]
                + [k["name"] for k in d.get("keyboards", [])])

    def device_name_matches(self, ours, shown):
        s = slug(ours)
        if shown == s:
            return True
        return shown.startswith(s + "-") and shown[len(s) + 1:].isdigit()

    def pin_pointer_config(self, shown):
        """A per-device override, so a global natural_scroll or left_handed in
        the user's config never reaches our device."""
        lua = (f"hl.device({{ name = {lua_str(shown)}, "
               "natural_scroll = false, left_handed = false })")
        try:
            self.ipc.eval(lua)
            ok = True
        except BackendError:
            ok = False
        return {"natural_scroll": ok, "left_handed": ok}

    # --- capture ---

    def grab(self, x, y, w, h, scale_to=None):
        proc = subprocess.run(
            ["grim", "-c", "-g", f"{x},{y} {w}x{h}", "-t", "png", "-"],
            capture_output=True, timeout=20,
        )
        if proc.returncode != 0 or not proc.stdout:
            raise BackendError(
                f"grim failed: {proc.stderr.decode(errors='replace').strip()[:300]}"
            )
        png = proc.stdout
        if not scale_to:
            return png
        if shutil.which("ffmpeg") is None:
            raise BackendError("ffmpeg not found; it scales the overview capture")
        proc = subprocess.run(
            ["ffmpeg", "-loglevel", "error", "-i", "-",
             "-vf", f"scale={scale_to[0]}:{scale_to[1]}:flags=lanczos",
             "-f", "image2", "-c:v", "png", "-"],
            input=png, capture_output=True, timeout=20,
        )
        if proc.returncode != 0 or not proc.stdout:
            raise BackendError(
                f"ffmpeg scale failed: {proc.stderr.decode(errors='replace').strip()[:300]}"
            )
        return proc.stdout

    # --- windows ---

    def _clients(self):
        return self.ipc.json("clients")

    def _active_address(self):
        a = self.ipc.json("activewindow")
        return a.get("address") if isinstance(a, dict) else None

    def active_window_id(self):
        addr = self._active_address()
        return int(addr, 16) if addr else None

    def activate(self, wid):
        addr = f"address:0x{int(wid):x}"
        self.ipc.dispatch(f'hl.dsp.focus({{ window = "{addr}" }})',
                          legacy=f"focuswindow {addr}")

    def warp_cursor(self, x, y):
        """A compositor-level warp: moves the pointer without any input device,
        which is what the proof contrasts our kernel device against."""
        x, y = int(x), int(y)
        self.ipc.dispatch(f"hl.dsp.cursor.move({{ x = {x}, y = {y} }})",
                          legacy=f"movecursor {x} {y}")

    def float_window(self, wid, x, y):
        """Test windows ask for a geometry that a tiling compositor ignores."""
        addr = f"address:0x{int(wid):x}"
        x, y = int(x), int(y)
        try:
            self.ipc.dispatch(f'hl.dsp.window.float({{ action = "on", window = "{addr}" }})',
                              legacy=f"setfloating {addr}")
            self.ipc.dispatch(
                f'hl.dsp.window.move({{ exact = true, x = {x}, y = {y}, window = "{addr}" }})',
                legacy=f"movewindowpixel exact {x} {y},{addr}")
        except BackendError:
            pass

    @staticmethod
    def _props_of(c):
        pid = c.get("pid")
        ws = c.get("workspace") or {}
        return {
            "wm_class": c.get("class") or "",
            "title": c.get("title") or "",
            "pid": pid if isinstance(pid, int) and pid > 0 else None,
            "desktop": ws.get("id"),
            "gtk_extents": None,
        }

    def window_props(self, wid):
        wid = int(wid)
        for c in self._clients():
            try:
                if int(c["address"], 16) == wid:
                    return self._props_of(c)
            except (KeyError, ValueError):
                continue
        return {"wm_class": "", "title": "", "pid": None, "desktop": None,
                "gtk_extents": None}

    def list_windows(self, only_visible=True):
        mons = self._monitors()
        by_id = {m["id"]: m for m in mons}
        active = self._active_address()
        windows = []
        for c in self._clients():
            if only_visible and (not c.get("mapped", True) or c.get("hidden")):
                continue
            size = c.get("size") or [0, 0]
            if size[0] < 40 or size[1] < 40:
                continue
            at = c.get("at") or [0, 0]
            props = self._props_of(c)
            ws = props["desktop"]
            mon = by_id.get(c.get("monitor"))
            shown = set()
            if mon:
                shown.add((mon.get("activeWorkspace") or {}).get("id"))
                special = (mon.get("specialWorkspace") or {}).get("id")
                if special:
                    shown.add(special)
            # No z-order query exists; tiled windows never overlap, floating sit
            # above them, fullscreen above that, and the special workspace over
            # everything. Focus recency orders the rest.
            history = c.get("focusHistoryID", 999)
            z = 1000 - (history if isinstance(history, int) and history >= 0 else 999)
            if c.get("floating"):
                z += 100_000
            if c.get("fullscreen"):
                z += 1_000_000
            if ws is not None and ws < 0:
                z += 10_000_000
            windows.append({
                "id": int(c["address"], 16),
                "hex": c["address"],
                "title": props["title"],
                "wm_class": props["wm_class"],
                "pid": props["pid"],
                "desktop": ws,
                "rect": [at[0], at[1], size[0], size[1]],
                "on_current_desktop": ws in shown,
                "active": c["address"] == active,
                "has_shadow": False,
                "z": z,
            })
        return windows

    def current_desktop(self):
        return (self._focused_monitor().get("activeWorkspace") or {}).get("id")

    def work_area(self):
        m = self._focused_monitor()
        lw, lh = self._logical(m)
        left, top, right, bottom = (m.get("reserved") or [0, 0, 0, 0])[:4]
        return (m["x"] + left, m["y"] + top, lw - left - right, lh - top - bottom)

    def monitors(self):
        out = []
        for m in self._monitors():
            lw, lh = self._logical(m)
            out.append({"name": m["name"], "geometry": f"{lw}x{lh}+{m['x']}+{m['y']}"})
        return out

    # --- keyboard ---

    def _option_str(self, name):
        opt = self.ipc.json(f"getoption {name}")
        val = opt.get("str") if isinstance(opt, dict) else None
        if not val or val == EMPTY:
            return ""
        return val

    def xkb_rule_names(self):
        """The compositor's XKB settings. XWayland's root window carries the
        same names but drops the options, so it cannot be used here."""
        return tuple(
            self._option_str(f"input:kb_{k}")
            for k in ("rules", "model", "layout", "variant", "options")
        )

    def type_foreign(self, keyboard, text):
        """Clipboard plus a real ctrl+v keystroke. The previous clipboard text is
        put back afterwards, best effort."""
        if shutil.which("wl-copy") is None:
            raise BackendError(
                f"cannot type {text!r}: the layout has no key for it and wl-copy "
                "(wl-clipboard) is not installed for the paste fallback"
            )
        saved = None
        try:
            prev = subprocess.run(["wl-paste", "-n", "-t", "text"],
                                  capture_output=True, timeout=3)
            if prev.returncode == 0:
                saved = prev.stdout
        except (OSError, subprocess.SubprocessError):
            pass
        self._copy(text.encode())
        time.sleep(CLIPBOARD_SETTLE)
        keyboard.key("ctrl+v", gate=False)
        if saved is not None:
            time.sleep(PASTE_SETTLE)
            self._copy(saved)

    @staticmethod
    def _copy(data):
        # wl-copy forks a server for the selection; keep our stdio (the MCP
        # channel) out of its hands.
        subprocess.run(["wl-copy"], input=data, stdout=subprocess.DEVNULL,
                       stderr=subprocess.DEVNULL, timeout=3, check=False)

    # --- session ---

    def screen_locked(self):
        """An active ext-session-lock is one of the reasons a monitor cannot go
        solitary, and Hyprland has no more direct answer."""
        for m in self._monitors():
            if "LOCK" in (m.get("solitaryBlockedBy") or []):
                return True
        return False
