"""The focus contract.

uinput has no per-window targeting. Unlike `xdotool type --window <id>`, events
always follow keyboard focus, exactly like a physical keyboard. That makes focus
a precondition rather than a detail, and it creates one specific hazard: Claude
Code runs in a terminal *on the screen it is driving*, so an unguarded `type`
call types into its own prompt and Return submits it. The agent then reads its
own injected text back as a user turn.

So: resolve our own process ancestry at startup, deny any window owned by it,
and verify focus both before and after every burst.

Activation is a request to the window manager (an EWMH client message on X, a
focuswindow dispatch on Hyprland) -- not input injection -- so it does not
weaken the driver-level guarantee.
"""

import os
import time
from contextlib import contextmanager

from . import backend as _backend
from .backend import BackendError
from .windows import active_window_id, window_at, window_props

PID_CACHE_TTL = 1.0


class FocusError(RuntimeError):
    pass


def ancestor_pids(pid=None, limit=40):
    """Every pid from here up to init."""
    pid = pid or os.getpid()
    chain = []
    for _ in range(limit):
        chain.append(pid)
        if pid <= 1:
            break
        try:
            with open(f"/proc/{pid}/status") as fh:
                parent = None
                for line in fh:
                    if line.startswith("PPid:"):
                        parent = int(line.split()[1])
                        break
        except (OSError, ValueError):
            break
        if parent is None or parent == pid:
            break
        pid = parent
    return chain


def process_name(pid):
    try:
        with open(f"/proc/{pid}/comm") as fh:
            return fh.read().strip()
    except OSError:
        return "?"


def activate(wid, timeout=2.0):
    """Ask the window manager to focus a window, then confirm it actually took."""
    try:
        _backend.get().activate(int(wid))
    except BackendError:
        return False
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if active_window_id() == int(wid):
            return True
        time.sleep(0.02)
    return False


class FocusPolicy:
    def __init__(self, extra_pids=(), extra_wids=()):
        self.ancestors = set(ancestor_pids())
        self.extra_pids = set(extra_pids)
        self.extra_wids = set(int(w) for w in extra_wids)
        self._cache = {}
        self._cache_at = 0.0

    # --- introspection ---

    def ancestry(self):
        return [(pid, process_name(pid)) for pid in sorted(self.ancestors, reverse=True)]

    def own_windows(self, windows):
        return [w for w in windows if self._is_own(w.get("pid"), w["id"])]

    def _is_own(self, pid, wid):
        return (
            int(wid) in self.extra_wids
            or (pid is not None and (pid in self.ancestors or pid in self.extra_pids))
        )

    # --- the gate ---

    def window_pid(self, wid):
        now = time.monotonic()
        if now - self._cache_at > PID_CACHE_TTL:
            self._cache.clear()
            self._cache_at = now
        if wid not in self._cache:
            self._cache[wid] = window_props(wid)
        return self._cache[wid]

    def inspect(self, wid):
        """(denied, reason, props) for a window id."""
        if wid is None:
            return True, "no window currently has focus", {}
        props = self.window_pid(wid)
        pid = props.get("pid")
        if int(wid) in self.extra_wids:
            return True, f"window 0x{wid:x} is explicitly denied", props
        if pid is not None and pid in self.ancestors:
            return (
                True,
                f"window 0x{wid:x} belongs to pid {pid} ({process_name(pid)}), which is "
                "an ancestor of this server -- that is Claude Code's own terminal",
                props,
            )
        if pid is not None and pid in self.extra_pids:
            return True, f"pid {pid} is explicitly denied", props
        return False, "", props

    def check(self, wid=None):
        wid = active_window_id() if wid is None else wid
        denied, reason, props = self.inspect(wid)
        if denied:
            raise FocusError(
                f"refusing to act: {reason}. "
                "Focus a different window first (focus_window), or the keystrokes "
                "would land in this conversation."
            )
        return wid, props

    def check_point(self, x, y, windows=None):
        """Gate for clicks and scrolls.

        X delivers pointer events to the window under the cursor, not to the
        focused one, so a focus-only denylist would let a click through to a
        window we would refuse to type into.
        """
        target = window_at(x, y, windows)
        if target is None:
            return None  # desktop background or an unmanaged surface
        if self._is_own(target.get("pid"), target["id"]):
            raise FocusError(
                f"refusing to click at ({x},{y}): that point is inside "
                f"{target['hex']} {target['wm_class']} "
                f"{target['title'][:50]!r}, which belongs to this server's own "
                "process tree."
            )
        return target

    @contextmanager
    def guard(self, require_stable=True):
        """Verify focus before a burst, and that it did not move during it.

        A GNOME overview, an Alt-Tab, or a notification stealing focus mid-burst
        would silently redirect the rest of the keystrokes somewhere else.
        """
        before, props = self.check()
        yield before, props
        if not require_stable:
            return
        after = active_window_id()
        if after != before:
            _, _, after_props = self.inspect(after)
            raise FocusError(
                f"focus moved during the action: was 0x{before:x} "
                f"({props.get('wm_class') or '?'}), now "
                f"0x{after:x} ({after_props.get('wm_class') or '?'}). "
                "Some of the input may have landed in the wrong window."
            )


def describe(policy, windows):
    lines = ["process ancestry (all denied):"]
    for pid, name in policy.ancestry():
        lines.append(f"  pid {pid:<10} {name}")
    own = policy.own_windows(windows)
    lines.append("")
    if own:
        lines.append(f"{len(own)} window(s) owned by this ancestry -- permanently denied:")
        for w in own:
            lines.append(f"  {w['hex']}  {w['wm_class']}  {w['title'][:60]!r}")
    else:
        lines.append("no on-screen window belongs to this ancestry")
    wid = active_window_id()
    denied, reason, props = policy.inspect(wid)
    lines.append("")
    lines.append(f"focused now: 0x{wid:x} {props.get('wm_class') or '?'} "
                 f"{(props.get('title') or '')[:50]!r}")
    lines.append(f"  -> {'DENIED: ' + reason if denied else 'allowed'}")
    return "\n".join(lines)
