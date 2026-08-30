"""Desktop state as text.

Window titles read off a 0.3x-scaled 5120px screenshot are 4.5px tall and
unreadable; read as text they are free and exact. This is the orientation
primitive, not the overview screenshot.

Each backend returns windows as dicts with the same keys:

    id        int         hex       '0x...'
    title     str         wm_class  str          pid  int | None
    desktop   int | None  rect      [x, y, w, h]
    on_current_desktop    active    has_shadow   z (higher is on top)
"""

from . import backend as _backend


def _b():
    return _backend.get()


def window_props(wid):
    return _b().window_props(wid)


def active_window_id():
    return _b().active_window_id()


def current_desktop():
    return _b().current_desktop()


def work_area():
    return _b().work_area()


def monitors():
    return _b().monitors()


def list_windows(only_visible=True, on_current_desktop_only=False):
    windows = _b().list_windows(only_visible=only_visible)
    if on_current_desktop_only:
        windows = [w for w in windows if w["on_current_desktop"]]
    windows.sort(key=lambda w: (not w["active"], w["rect"][0], w["rect"][1]))
    return windows


def window_at(x, y, windows=None):
    """The topmost window containing a point.

    Clicks and scrolls are delivered to the window under the pointer, not to the
    focused one, so this is the check that matters before pressing a button.
    """
    wins = list_windows() if windows is None else windows
    hits = [
        w for w in wins
        if w["on_current_desktop"]
        and w["rect"][0] <= x < w["rect"][0] + w["rect"][2]
        and w["rect"][1] <= y < w["rect"][1] + w["rect"][3]
    ]
    if not hits:
        return None
    return max(hits, key=lambda w: w.get("z", -1))


def describe(width=None, height=None):
    """Everything the model needs to orient, as text. Zero image tokens."""
    wins = list_windows()
    lines = []
    wa = work_area()
    if width and height:
        lines.append(f"screen {width}x{height}")
    if wa:
        lines.append(f"work area {wa[0]},{wa[1]} {wa[2]}x{wa[3]} (panels occupy the rest)")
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
