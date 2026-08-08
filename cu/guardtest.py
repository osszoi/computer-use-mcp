"""python3 -m cu.guardtest

Proves the guard layer, above all that aborting mid-drag still lifts the button.

The abort is tripped programmatically here rather than by touching the desk, so
the test is deterministic -- the watcher that trips it from real input is
verified separately.

Button state is read back with EVIOCGKEY against our own device node, i.e. the
kernel's opinion rather than our own bookkeeping. A leaked button would show up
there even if `held` were cleared.
"""

import fcntl
import os
import sys
import threading
import time

from . import _uapi as u
from .focus import FocusPolicy
from .guard import (
    AbortError,
    AbortLatch,
    AuditLog,
    GuardError,
    Guards,
    RateLimiter,
    SecretScanner,
    SessionGuard,
    TouchWatcher,
)
from .keyboard import EVIOCGKEY_96, KEY_BITMAP_BYTES, Keyboard, test_wpm
from .session import DriverSession

BOLD = "\033[1m"
DIM = "\033[2m"
GREEN = "\033[32m"
RED = "\033[31m"
RESET = "\033[0m"


def kernel_key_state(evdev_path, code):
    """True if the kernel currently believes `code` is held on that device."""
    fd = os.open(evdev_path, os.O_RDONLY | os.O_NONBLOCK)
    try:
        buf = bytearray(KEY_BITMAP_BYTES)
        fcntl.ioctl(fd, EVIOCGKEY_96, buf)
        return bool(buf[code // 8] & (1 << (code % 8)))
    finally:
        os.close(fd)


def run():
    results = []

    def check(name, ok, detail=""):
        results.append((name, bool(ok)))
        tag = f"{GREEN}PASS{RESET}" if ok else f"{RED}FAIL{RESET}"
        print(f"  [{tag}] {name}")
        if detail:
            print(f"         {DIM}{detail}{RESET}")

    print(f"\n{BOLD}computer-use :: guards{RESET}\n")

    # ---- latch semantics, no devices needed ----
    latch = AbortLatch(quiet_period=0.4, hard_after=99)
    latch.check()
    latch.trip("test")
    raised = False
    try:
        latch.check()
    except AbortError:
        raised = True
    check("a tripped latch blocks actions", raised)

    bypassed = True
    try:
        with latch.unwinding():
            latch.check()
    except AbortError:
        bypassed = False
    check("cleanup emits bypass the latch (unwinding)", bypassed,
          "without this a mid-drag abort cannot release its own button")

    time.sleep(0.5)
    cleared = True
    try:
        latch.check()
    except AbortError:
        cleared = False
    check("auto-clears after the desk goes quiet", cleared,
          f"quiet period {latch.quiet_period}s")

    # Auto-clear cycles accumulate toward a hard latch; an explicit resume() is
    # the user taking charge, so it resets the count.
    hard = AbortLatch(quiet_period=0.05, hard_after=3)
    for _ in range(3):
        hard.trip("repeated")
        time.sleep(0.12)
        try:
            hard.check()
        except AbortError:
            pass
    stayed = False
    try:
        hard.check()
    except AbortError as exc:
        stayed = "explicitly resumed" in str(exc)
    check("hard-latches after repeated aborts", stayed,
          "three auto-cleared aborts stop being waitable-out")

    hard.resume()
    reset = True
    try:
        hard.check()
    except AbortError:
        reset = False
    check("an explicit resume clears a hard latch", reset)

    # ---- rate limiter ----
    rl = RateLimiter(per_minute=5, blind_streak=1000)
    for _ in range(5):
        rl.check()
    tripped = False
    try:
        rl.check()
    except GuardError as exc:
        tripped = "rate limit" in str(exc)
    check("rate limiter caps actions per minute", tripped, "5/minute in this test")

    rl2 = RateLimiter(per_minute=1000, blind_streak=3)
    for _ in range(3):
        rl2.check()
    blind = False
    try:
        rl2.check()
    except GuardError as exc:
        blind = "without looking" in str(exc)
    check("refuses to act blind for too long", blind,
          "forces a screenshot between bursts of actions")
    rl2.note_capture()
    rl2.check()
    check("a capture resets the blind streak", True)

    # ---- secrets ----
    sc = SecretScanner()
    positives = {
        "sk-ant-api03-" + "x" * 40: "anthropic_key",
        "ghp_" + "a" * 36: "github_token",
        "AKIAIOSFODNN7EXAMPLE": "aws_access_key",
        "AIza" + "b" * 35: "google_api_key",
        "-----BEGIN RSA PRIVATE KEY-----": "private_key_pem",
        "xoxb-123456789012-abcdefghijkl": "slack_token",
    }
    missed = [t for t in positives if not sc.scan(t)]
    check("catches credential-shaped strings", not missed,
          f"{len(positives)} patterns tested" if not missed else f"missed {missed}")

    benign = [
        "git checkout 3f2a1b9c4d5e6f7a8b9c0d1e2f3a4b5c6d7e8f90",
        "the quick brown fox jumps over the lazy dog",
        "SELECT * FROM users WHERE id = 42;",
        "docker run -it --rm ubuntu:24.04 /bin/bash",
        "https://github.com/anthropics/claude-code/pull/1234",
    ]
    false_pos = [t for t in benign if sc.scan(t)]
    check("does not fire on ordinary developer text", not false_pos,
          "git SHAs, SQL, URLs and shell all pass"
          if not false_pos else f"false positives: {false_pos}")

    # ---- session guards ----
    sg = SessionGuard()
    t0 = time.perf_counter()
    locked = sg.screen_locked()
    cost = (time.perf_counter() - t0) * 1000
    t0 = time.perf_counter()
    sg.screen_locked()
    cached = (time.perf_counter() - t0) * 1000
    check("screen-lock state readable and cached", locked is False and cached < cost,
          f"first call {cost:.0f} ms, cached {cached:.3f} ms; locked={locked}")
    check("our VT is in the foreground", sg.vt_is_ours(),
          f"session VT {sg.vtnr}, foreground "
          f"{open('/sys/class/tty/tty0/active').read().strip()}")

    # ---- audit log ----
    audit = AuditLog(max_frames=3, max_age_days=365)
    entry = audit.record("test", {"note": "guardtest"}, frame_png=b"\x89PNG\r\n\x1a\n" + b"0" * 100)
    st = audit.status()
    mode = oct(os.stat(audit.dir).st_mode & 0o777)
    check("audit log writes a record and a frame", "frame" in entry and st["frames"] >= 1,
          f"{st['log']}  dir mode {mode}")
    check("audit directory is not world readable", mode == "0o700", f"mode {mode}")
    for i in range(6):
        audit.record("test", {"i": i}, frame_png=b"\x89PNG\r\n\x1a\n" + b"0" * 100)
    st = audit.status()
    check("retention caps the number of frames", st["frames"] <= 3,
          f"{st['frames']} frames kept with max_frames=3, enforced on every write")

    # ---- the real thing: mid-drag abort ----
    session = DriverSession(policy=FocusPolicy())
    session.start()
    guards = Guards(audit=False)
    session.attach_guards(guards)
    node = session.pointer.evdev_path
    home = session.cursor()

    try:
        down_before = kernel_key_state(node, u.BTN_LEFT)

        def trip_soon():
            time.sleep(0.08)
            guards.latch.trip("simulated physical input")

        threading.Thread(target=trip_soon, daemon=True).start()
        aborted = False
        try:
            # a long, safe drag across empty desktop
            session.drag(120, 500, 900, 900, steps=40)
        except AbortError:
            aborted = True
        time.sleep(0.1)
        down_after = kernel_key_state(node, u.BTN_LEFT)

        check("a drag aborts mid-motion when the latch trips", aborted,
              "the check runs between emitted events, not just before the action")
        check("the held button is released on abort", not down_after,
              f"EVIOCGKEY on {node}: BTN_LEFT before={down_before} after={down_after} "
              "-- the kernel's view, not our bookkeeping")
        check("no keys or buttons left held", not session.pointer.held,
              f"held={sorted(session.pointer.held)}")

        guards.latch.resume()

        # ---- mid-type abort ----
        kb = Keyboard(session)
        def trip_typing():
            time.sleep(0.25)
            guards.latch.trip("simulated physical input")
        threading.Thread(target=trip_typing, daemon=True).start()
        typed_aborted = False
        try:
            kb.type_text("a" * 60, wpm=test_wpm(), gate=False)
        except AbortError:
            typed_aborted = True
        time.sleep(0.1)
        shift_down = kernel_key_state(session.keyboard.evdev_path, 42)
        check("typing aborts part-way through a string", typed_aborted)
        check("no modifier left stuck after a typing abort", not shift_down,
              f"EVIOCGKEY LEFTSHIFT={shift_down}")
        guards.latch.resume()
        kb.close()

        # ---- the watcher itself ----
        with TouchWatcher(guards.latch) as tw:
            check("touch watcher is watching real devices", tw.devices > 0,
                  f"{tw.devices} physical input nodes; our own are excluded")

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
    for name, ok in results:
        if not ok:
            print(f"    {RED}x{RESET} {name}")
    print()
    return 1


def live():
    """Type slowly into a scratch window and wait for the user to abort it."""
    from .focus import activate
    from .selftest import Scratch

    print(f"\n{BOLD}computer-use :: live abort demo{RESET}\n")
    print("  A window will open and Claude will start typing into it slowly.")
    print(f"  {BOLD}Touch your mouse or keyboard at any point to stop it.{RESET}")
    print(f"{DIM}  Nothing else on your desktop receives input.{RESET}\n")

    session = DriverSession(policy=FocusPolicy())
    session.start()
    guards = Guards(audit=False)
    session.attach_guards(guards)
    home = session.cursor()

    text = ("this sentence is being typed one character at a time by a virtual "
            "keyboard the kernel believes is real hardware, and it will keep "
            "going until you touch something ")
    try:
        with guards:
            with Scratch(session.width // 2 - 420, session.height // 2 - 200,
                         cols=94, rows=12, title="cu-live-abort",
                         body="cat > /dev/null") as scratch:
                activate(scratch.wid)
                time.sleep(0.5)
                kb = Keyboard(session)
                t0 = time.perf_counter()
                try:
                    kb.type_text(text * 3, wpm=90, gate=False)
                    print(f"  {DIM}finished without interruption -- "
                          f"you never touched anything{RESET}\n")
                    outcome = 0
                except AbortError as exc:
                    dt = time.perf_counter() - t0
                    print(f"  {GREEN}{BOLD}ABORTED{RESET} after {dt:.1f}s")
                    print(f"{DIM}  {exc}{RESET}\n")
                    outcome = 0
                shift = kernel_key_state(session.keyboard.evdev_path, 42)
                held = sorted(session.pointer.held) + sorted(session.keyboard.held)
                print(f"  keys still held: {held or 'none'}")
                print(f"  LEFTSHIFT per the kernel: {shift}")
                kb.close()
    finally:
        try:
            session.move_to_verified(*home)
        except Exception:
            pass
        session.stop()
    print()
    return outcome


def main():
    try:
        if "--live" in sys.argv:
            return live()
        return run()
    except Exception as exc:
        print(f"\n{RED}guardtest error:{RESET} {exc}\n", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
