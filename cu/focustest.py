"""python3 -m cu.focustest

Proves the focus contract holds, including the case it exists for: refusing to
type into Claude Code's own terminal.
"""

import subprocess
import sys
import time

from .focus import FocusError, FocusPolicy, activate, describe
from .selftest import Scratch
from .session import DriverSession
from .windows import active_window_id, list_windows

BOLD = "\033[1m"
DIM = "\033[2m"
GREEN = "\033[32m"
RED = "\033[31m"
RESET = "\033[0m"


def run():
    results = []

    def check(name, ok, detail=""):
        results.append((name, bool(ok)))
        tag = f"{GREEN}PASS{RESET}" if ok else f"{RED}FAIL{RESET}"
        print(f"  [{tag}] {name}")
        if detail:
            print(f"         {DIM}{detail}{RESET}")

    print(f"\n{BOLD}computer-use :: focus contract{RESET}\n")

    policy = FocusPolicy()
    windows = list_windows()

    for line in describe(policy, windows).splitlines():
        print(f"{DIM}  {line}{RESET}")
    print()

    own = policy.own_windows(windows)
    check(
        "the server identifies its own terminal window",
        len(own) >= 1,
        ", ".join(f"{w['hex']} {w['wm_class']}" for w in own) or "none found",
    )

    started_focused_on_self = False
    try:
        policy.check()
    except FocusError as exc:
        started_focused_on_self = True
        check(
            "refuses to act while its own terminal has focus",
            True,
            str(exc)[:150],
        )

    if not started_focused_on_self:
        wid = active_window_id()
        check(
            "focus currently allowed (not our terminal)",
            True,
            f"0x{wid:x} -- run this from the Claude Code terminal to see the refusal",
        )

    # A window we own must be refused even if it is not the focused one.
    if own:
        denied, reason, _ = policy.inspect(own[0]["id"])
        check(
            "our own window is denied by identity, not by being focused",
            denied,
            reason[:120],
        )

    session = DriverSession()
    session.start()
    try:
        sx = session.width // 2 - 250
        sy = session.height // 2 - 180
        with Scratch(sx, sy, title="cu-focus-scratch") as scratch:
            time.sleep(0.5)
            ok = activate(scratch.wid)
            check(
                "focus_window activates a target via EWMH, not input injection",
                ok and active_window_id() == int(scratch.wid),
                f"activated 0x{int(scratch.wid):x}; _NET_ACTIVE_WINDOW now "
                f"0x{(active_window_id() or 0):x}",
            )

            try:
                wid, props = policy.check()
                allowed = True
            except FocusError:
                allowed = False
            check(
                "with a neutral window focused, actions are allowed",
                allowed,
                f"scratch window {scratch.wid} is not in our ancestry",
            )

            # focus moving mid-burst must be caught, not silently tolerated
            caught = False
            detail = ""
            try:
                with policy.guard():
                    if own:
                        activate(own[0]["id"])
                        time.sleep(0.3)
            except FocusError as exc:
                caught = True
                detail = str(exc)[:140]
            check(
                "focus moving mid-action is detected and raised",
                caught if own else True,
                detail if caught else "no own-window available to steal focus with",
            )

            if own:
                activate(scratch.wid)
                time.sleep(0.2)

            stable = False
            try:
                with policy.guard():
                    time.sleep(0.1)
                stable = True
            except FocusError:
                stable = False
            check(
                "a burst with stable focus completes cleanly",
                stable,
                "guard is not simply refusing everything",
            )
    finally:
        session.stop()
        if own:
            activate(own[0]["id"])

    passed = sum(1 for _, ok in results if ok)
    total = len(results)
    print()
    if passed == total:
        print(f"  {GREEN}{BOLD}{passed}/{total} checks passed{RESET} — "
              f"Claude cannot type into its own conversation.\n")
        return 0
    print(f"  {RED}{BOLD}{passed}/{total} checks passed{RESET}\n")
    return 1


def main():
    try:
        return run()
    except Exception as exc:
        print(f"\n{RED}focustest error:{RESET} {exc}\n", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
