"""python3 -m cu.selftest

Verifies buttons, scroll and drag by reading libinput's event stream.

Clicks land on whatever is under the cursor, so this spawns its own xterm and
works only inside it. Nothing of yours receives an event.

Deliberately absent: a zero-gap rapid-click test. Tripping libinput's bounce
filter latches the device into spurious-debounce mode for the rest of its
lifetime ("Enabling spurious button debouncing" is one-way), so the failure
mode is verified by staying clear of it, not by reproducing it.
"""

import fcntl
import os
import re
import subprocess
import sys
import time

from . import backend as _backend
from . import windows
from .keyboard import (
    EVIOCGKEY_96,
    KEY_BITMAP_BYTES,
    Keyboard,
    KeyboardError,
    test_wpm,
)
from .proof import Capture, parse
from .session import BUTTON_GAP, DriverSession, SCROLL_DETENT

BOLD = "\033[1m"
DIM = "\033[2m"
GREEN = "\033[32m"
RED = "\033[31m"
RESET = "\033[0m"

BTN_CODES = {"left": 272, "right": 273, "middle": 274}
LEFTCTRL = 29


def kernel_key_state(evdev_path, code):
    """The kernel's own view of whether a key is held on that device."""
    fd = os.open(evdev_path, os.O_RDONLY | os.O_NONBLOCK)
    try:
        buf = bytearray(KEY_BITMAP_BYTES)
        fcntl.ioctl(fd, EVIOCGKEY_96, buf)
        return bool(buf[code // 8] & (1 << (code % 8)))
    finally:
        os.close(fd)


BUTTON_RE = re.compile(r"(BTN_\w+)\s+\((\d+)\)\s+(pressed|released)")
SCROLL_RE = re.compile(r"(vert|horiz)\s+(-?[\d.]+)")


class Scratch:
    """A disposable xterm to receive the test clicks.

    Runs under XWayland on Hyprland, where a tiling compositor ignores the
    requested geometry -- so the window is floated and moved into place once it
    appears. Its rect is always read back, never assumed.
    """

    def __init__(self, x, y, cols=72, rows=18, bg="#101817", fg="#8fd6c8",
                 title="cu-selftest-scratch", body=None):
        self.x = x
        self.y = y
        self.geom = f"{cols}x{rows}+{x}+{y}"
        self.bg = bg
        self.fg = fg
        self.title = title
        self.body = body or (
            "printf '\\n  computer-use self-test scratch window\\n"
            "  clicks, scrolls and drags land here -- not on your desktop\\n\\n'; "
            "sleep 120"
        )
        self.proc = None
        self.wid = None
        self.rect = None
        self._placed = False

    # xterm reports a 10x17 placeholder before it is mapped, and on X the frame
    # window shows up next to the client. Accepting either would send clicks to
    # the screen corner, so demand a plausible, stable rectangle and fail rather
    # than guess.
    MIN_W = 200
    MIN_H = 100

    def __enter__(self):
        self.proc = subprocess.Popen(
            [
                "xterm",
                "-title", self.title,
                "-geometry", self.geom,
                "-bg", self.bg, "-fg", self.fg,
                "-b", "0",
                # Arch's xterm sends ^H for BackSpace while the tty erase char is
                # ^?; Debian's is patched to DEL already. Pin it so `cat` erases.
                "-xrm", "*backarrowKey: false",
                "-e", "bash", "-c", self.body,
            ],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        deadline = time.monotonic() + 10
        stable = None
        while time.monotonic() < deadline:
            best = self._best_candidate()
            if best is not None:
                if not self._placed:
                    _backend.get().float_window(self.wid, self.x, self.y)
                    self._placed = True
                    stable = None
                    time.sleep(0.2)
                    continue
                if stable is not None and best == stable:
                    self.rect = best
                    return self
                stable = best
            time.sleep(0.15)
        raise RuntimeError(
            f"no scratch window at least {self.MIN_W}x{self.MIN_H} appeared; "
            "refusing to click at an unverified location"
        )

    def _best_candidate(self):
        best = None
        for w in windows.list_windows(only_visible=False):
            if w["title"] != self.title:
                continue
            x, y, ww, hh = w["rect"]
            if ww < self.MIN_W or hh < self.MIN_H:
                continue
            if best is None or ww * hh < best["w"] * best["h"]:
                best = {"x": x, "y": y, "w": ww, "h": hh}
                self.wid = w["id"]
        return best

    def center(self):
        r = self.rect
        return r["x"] + r["w"] // 2, r["y"] + r["h"] // 2

    def __exit__(self, *exc):
        if self.proc and self.proc.poll() is None:
            self.proc.terminate()
            try:
                self.proc.wait(timeout=3)
            except subprocess.TimeoutExpired:
                self.proc.kill()
        return False


def buttons_in(lines, node):
    out = []
    for dev, kind, line in parse(lines):
        if dev != node or kind != "POINTER_BUTTON":
            continue
        m = BUTTON_RE.search(line)
        if m:
            out.append((m.group(1), int(m.group(2)), m.group(3)))
    return out


def scrolls_in(lines, node):
    out = []
    for dev, kind, line in parse(lines):
        if dev != node or not kind.startswith("POINTER_SCROLL"):
            continue
        axes = {a: float(v) for a, v in SCROLL_RE.findall(line)}
        out.append(axes)
    return out


def kinds_in(lines, node):
    return [kind for dev, kind, _ in parse(lines) if dev == node]


def run():
    results = []

    def check(name, ok, detail=""):
        results.append((name, bool(ok)))
        tag = f"{GREEN}PASS{RESET}" if ok else f"{RED}FAIL{RESET}"
        print(f"  [{tag}] {name}")
        if detail:
            print(f"         {DIM}{detail}{RESET}")

    print(f"\n{BOLD}computer-use :: pointer action self-test{RESET}\n")

    session = DriverSession()
    session.start()
    node = session.pointer.evdev_path.rsplit("/", 1)[-1]
    home = session.cursor()

    sx = session.width // 2 - 300
    sy = session.height // 2 - 200

    try:
        with Scratch(sx, sy) as scratch:
            cx, cy = scratch.center()
            print(f"{DIM}  scratch xterm at {scratch.rect['x']},{scratch.rect['y']} "
                  f"{scratch.rect['w']}x{scratch.rect['h']} -- clicking at {cx},{cy}{RESET}\n")
            time.sleep(0.5)

            with Capture() as cap:
                time.sleep(0.8)

                mark = cap.mark()
                session.click("left", x=cx, y=cy)
                time.sleep(0.3)
                single = buttons_in(cap.since(mark), node)

                mark = cap.mark()
                session.click("left", count=2)
                time.sleep(0.3)
                double = buttons_in(cap.since(mark), node)

                mark = cap.mark()
                session.click("right")
                time.sleep(0.3)
                right = buttons_in(cap.since(mark), node)

                mark = cap.mark()
                session.click("middle")
                time.sleep(0.3)
                middle = buttons_in(cap.since(mark), node)

                mark = cap.mark()
                session.click("left", count=5)
                time.sleep(0.4)
                rapid = buttons_in(cap.since(mark), node)

                mark = cap.mark()
                session.scroll("down", 3)
                time.sleep(0.3)
                sc_down = scrolls_in(cap.since(mark), node)

                mark = cap.mark()
                session.scroll("up", 2)
                time.sleep(0.3)
                sc_up = scrolls_in(cap.since(mark), node)

                mark = cap.mark()
                session.scroll("right", 1)
                time.sleep(0.3)
                sc_right = scrolls_in(cap.since(mark), node)

                mark = cap.mark()
                r = scratch.rect
                session.drag(r["x"] + 40, r["y"] + 60, r["x"] + r["w"] - 40, r["y"] + r["h"] - 40)
                time.sleep(0.3)
                drag_lines = cap.since(mark)
                drag_seq = kinds_in(drag_lines, node)
                drag_btns = buttons_in(drag_lines, node)

                # --- modifiers on a pointer action (ctrl+click) ---
                kb = Keyboard(session, wpm=test_wpm())
                kbd_node = session.keyboard.evdev_path
                ctrl_before = kernel_key_state(kbd_node, LEFTCTRL)
                mark = cap.mark()
                with kb.holding("ctrl"):
                    ctrl_during = kernel_key_state(kbd_node, LEFTCTRL)
                    session.click("left", x=cx, y=cy)
                ctrl_after = kernel_key_state(kbd_node, LEFTCTRL)
                time.sleep(0.3)
                mod_lines = cap.since(mark)
                mod_btns = buttons_in(mod_lines, node)

                bad_mod = None
                try:
                    with kb.holding("nosuchmod"):
                        pass
                except KeyboardError as exc:
                    bad_mod = str(exc)
                ctrl_after_bad = kernel_key_state(kbd_node, LEFTCTRL)

                stuck_after_error = None
                try:
                    with kb.holding("ctrl"):
                        raise RuntimeError("simulated failure mid-action")
                except RuntimeError:
                    stuck_after_error = kernel_key_state(kbd_node, LEFTCTRL)
                kb.close()

        print()
        check(
            "single left click -> one press + one release",
            single == [("BTN_LEFT", 272, "pressed"), ("BTN_LEFT", 272, "released")],
            f"{single}",
        )
        check(
            "double click -> 4 events, none dropped",
            len(double) == 4 and all(b[1] == 272 for b in double),
            f"{len(double)} events at {BUTTON_GAP * 1000:.0f}ms gap",
        )
        check(
            "right click maps to BTN_RIGHT (not swapped)",
            right == [("BTN_RIGHT", 273, "pressed"), ("BTN_RIGHT", 273, "released")],
            "left-handed would have made this BTN_LEFT",
        )
        check(
            "middle click maps to BTN_MIDDLE",
            middle == [("BTN_MIDDLE", 274, "pressed"), ("BTN_MIDDLE", 274, "released")],
            f"{middle}",
        )
        check(
            f"5 rapid clicks -> 10 events, zero debounce loss",
            len(rapid) == 10,
            f"got {len(rapid)}/10 at our {BUTTON_GAP * 1000:.0f}ms gap "
            f"(below 12ms libinput starts dropping)",
        )
        # libinput normalises to "positive is down/right"; the kernel's
        # REL_WHEEL_HI_RES is the opposite ("positive is away from the user"),
        # so a correct down-scroll emits -120 and is reported as +15.
        down_vert = [a.get("vert", 0) for a in sc_down]
        check(
            "scroll down -> 3 detents, libinput reports positive vert",
            len(sc_down) == 3 and all(v > 0 for v in down_vert),
            f"vert {down_vert} from REL_WHEEL_HI_RES -{SCROLL_DETENT} each",
        )
        up_vert = [a.get("vert", 0) for a in sc_up]
        check(
            "scroll up -> 2 detents, libinput reports negative vert",
            len(sc_up) == 2 and all(v < 0 for v in up_vert),
            f"vert {up_vert} (natural-scroll would invert these)",
        )
        check(
            "horizontal scroll works",
            len(sc_right) == 1 and sc_right[0].get("horiz", 0) > 0,
            f"{sc_right} -- worth having on a 5120px-wide screen",
        )
        press_at = drag_seq.index("POINTER_BUTTON") if "POINTER_BUTTON" in drag_seq else -1
        motions = sum(1 for k in drag_seq if k.startswith("POINTER_MOTION"))
        released_last = (
            len(drag_btns) == 2
            and drag_btns[0][2] == "pressed"
            and drag_btns[1][2] == "released"
        )
        between = 0
        if released_last:
            first = drag_seq.index("POINTER_BUTTON")
            last = len(drag_seq) - 1 - drag_seq[::-1].index("POINTER_BUTTON")
            between = sum(1 for k in drag_seq[first:last] if k.startswith("POINTER_MOTION"))
        check(
            "ctrl is actually held while the click happens",
            (not ctrl_before) and ctrl_during,
            f"EVIOCGKEY on our keyboard node: before={ctrl_before} during={ctrl_during}",
        )
        check(
            "ctrl is released after the action",
            not ctrl_after,
            "a stranded ctrl would silently change every later keystroke",
        )
        check(
            "the click still reaches libinput with the modifier held",
            len(mod_btns) == 2 and mod_btns[0][2] == "pressed",
            f"{mod_btns}",
        )
        check(
            "an unknown modifier is rejected and holds nothing",
            bad_mod is not None and not ctrl_after_bad,
            (bad_mod or "")[:90],
        )
        check(
            "a failure mid-action still releases the modifier",
            stuck_after_error is False,
            "released in a finally, so an exception cannot strand it down",
        )
        check(
            "drag: press, travel, release in order",
            released_last and between >= 15,
            f"{between} motion events while the button was held "
            f"({motions} total) -- a teleport would read as a click",
        )

    finally:
        try:
            session.move_to_verified(*home)
        except Exception:
            pass
        session.stop()

    passed = sum(1 for _, ok in results if ok)
    total = len(results)
    print()
    if passed == total:
        print(f"  {GREEN}{BOLD}{passed}/{total} checks passed{RESET}\n")
        return 0
    print(f"  {RED}{BOLD}{passed}/{total} checks passed{RESET}\n")
    return 1


def main():
    try:
        return run()
    except Exception as exc:
        print(f"\n{RED}selftest error:{RESET} {exc}\n", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
