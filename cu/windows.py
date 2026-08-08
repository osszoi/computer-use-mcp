"""Desktop state as text.

Window titles read off a 0.3x-scaled 5120px screenshot are 4.5px tall and
unreadable; read as text they are free and exact. This is the orientation
primitive, not the overview screenshot.

Geometry comes from `xwininfo` only. Both `xdotool getwindowgeometry` and
`wmctrl -lG` add a window's offset-within-frame to an already-absolute
coordinate -- measured live on this machine, they report 1812,700 where
xwininfo correctly reports 1800,644 with a relative offset of 12,56. The wrong
numbers look entirely plausible, so the bug presents as bad aim rather than as
a geometry error.
"""

import re
import subprocess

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


def active_window_id():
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


def stacking_order():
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


def window_at(x, y, windows=None):
    """The topmost window containing a point.

    Clicks and scrolls are delivered to the window under the pointer, not to the
    focused one, so this is the check that matters before pressing a button.
    """
    wins = list_windows() if windows is None else windows
    order = stacking_order()
    rank = {wid: i for i, wid in enumerate(order)}
    hits = [
        w for w in wins
        if w["on_current_desktop"]
        and w["rect"][0] <= x < w["rect"][0] + w["rect"][2]
        and w["rect"][1] <= y < w["rect"][1] + w["rect"][3]
    ]
    if not hits:
        return None
    return max(hits, key=lambda w: rank.get(w["id"], -1))


def current_desktop():
    out = _run(["xprop", "-root", "_NET_CURRENT_DESKTOP"])
    m = re.search(r"=\s*(\d+)", out)
    return int(m.group(1)) if m else None


def work_area():
    """The usable rect, excluding the GNOME top bar."""
    out = _run(["xprop", "-root", "_NET_WORKAREA"])
    nums = [int(n) for n in re.findall(r"\d+", out.split("=", 1)[-1])] if "=" in out else []
    return tuple(nums[:4]) if len(nums) >= 4 else None


def monitors():
    out = _run(["xrandr", "--listmonitors"])
    found = []
    for line in out.splitlines()[1:]:
        parts = line.split()
        if len(parts) >= 4:
            found.append({"name": parts[-1], "geometry": parts[-2]})
    return found


def list_windows(only_visible=True, on_current_desktop_only=False):
    ids = _run(["xdotool", "search", "--onlyvisible", "--name", ".*"]).split()
    if not ids:
        ids = _run(["xdotool", "search", "--name", ".*"]).split()

    desktop_now = current_desktop()
    active = active_window_id()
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

        on_current = props["desktop"] in (None, 0xFFFFFFFF, desktop_now)
        if on_current_desktop_only and not on_current:
            continue

        windows.append({
            "id": wid,
            "hex": f"0x{wid:x}",
            "title": props["title"],
            "wm_class": props["wm_class"],
            "pid": props["pid"],
            "desktop": props["desktop"],
            "rect": rect,
            "on_current_desktop": on_current,
            "active": wid == active,
            "has_shadow": bool(shadow),
        })

    windows.sort(key=lambda w: (not w["active"], w["rect"][0], w["rect"][1]))
    return windows


def describe(width=None, height=None):
    """Everything the model needs to orient, as text. Zero image tokens."""
    wins = list_windows()
    lines = []
    wa = work_area()
    if width and height:
        lines.append(f"screen {width}x{height}")
    if wa:
        lines.append(f"work area {wa[0]},{wa[1]} {wa[2]}x{wa[3]} (top bar occupies the rest)")
    mons = monitors()
    if mons:
        lines.append("monitors " + ", ".join(f"{m['name']} {m['geometry']}" for m in mons))
    desk = current_desktop()
    if desk is not None:
        lines.append(f"current desktop {desk}")
    lines.append("")
    lines.append(f"{len(wins)} windows:")
    for w in wins:
        x, y, ww, hh = w["rect"]
        flags = []
        if w["active"]:
            flags.append("ACTIVE")
        if not w["on_current_desktop"]:
            flags.append(f"desktop {w['desktop']}, NOT VISIBLE")
        if w["has_shadow"]:
            flags.append("csd-shadow-trimmed")
        tail = ("  [" + ", ".join(flags) + "]") if flags else ""
        lines.append(
            f"  {w['hex']}  {x},{y} {ww}x{hh}  {w['wm_class'] or '?'}  "
            f"{w['title'][:60]!r}{tail}"
        )
    return "\n".join(lines)
