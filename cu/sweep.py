"""python3 -m cu.sweep

Full-coverage accuracy validation of the absolute encoder.

Every X column, every Y row, the four corners, and N random targets -- each
moved to and then confirmed with XQueryPointer. Spot checks are not enough
here: the naive `round(px * 65535 / (dim-1))` encoder that most uinput examples
use passes any 4-point probe and still misses 35 of 5120 columns.

Takes ~10s on a 5120x1440 screen. Do not touch the mouse while it runs -- the
watcher will tell you if you did.
"""

import argparse
import random
import sys
import time

from .session import DriverSession
from .watch import HardwareWatcher

BOLD = "\033[1m"
DIM = "\033[2m"
GREEN = "\033[32m"
RED = "\033[31m"
YELLOW = "\033[33m"
RESET = "\033[0m"


class Sweeper:
    def __init__(self, session, budget=0.02):
        self.s = session
        self.budget = budget
        self.errors = []
        self.attempts = 0
        self.retries = 0

    def probe(self, x, y):
        self.attempts += 1
        want = self.s.move_to(x, y)
        deadline = time.perf_counter() + self.budget
        got = None
        while time.perf_counter() < deadline:
            got = self.s.x11.query_pointer()
            if got == want:
                return True, got
            time.sleep(0.0002)
        self.errors.append((want, got))
        return False, got

    def run_axis(self, axis, fixed, length, label):
        bad = 0
        for i in range(length):
            ok, _ = self.probe(*( (i, fixed) if axis == "x" else (fixed, i) ))
            bad += not ok
        return bad

    def run_random(self, n, seed=1337):
        rng = random.Random(seed)
        bad = 0
        for _ in range(n):
            x = rng.randrange(self.s.width)
            y = rng.randrange(self.s.height)
            ok, _ = self.probe(x, y)
            bad += not ok
        return bad

    def run_corners(self):
        w, h = self.s.width, self.s.height
        bad = 0
        for x, y in ((0, 0), (w - 1, 0), (0, h - 1), (w - 1, h - 1)):
            ok, _ = self.probe(x, y)
            bad += not ok
        return bad

    def run_repeat(self, n=200):
        """Same pixel over and over.

        The kernel drops an EV_ABS equal to the axis's last value, so a naive
        encoder makes this a silent no-op after the first move.
        """
        w, h = self.s.width, self.s.height
        target = (w // 3, h // 3)
        bad = 0
        for i in range(n):
            self.s.move_to(w // 2, h // 2)
            time.sleep(0.0005)
            ok, _ = self.probe(*target)
            bad += not ok
        return bad


def run(random_n=5000, seed=1337, budget=0.02):
    session = DriverSession()
    session.start()
    home = session.cursor()
    w, h = session.width, session.height

    print(f"\n{BOLD}computer-use :: absolute encoder accuracy sweep{RESET}")
    print(f"{DIM}  screen {w}x{h}   ABS range 0..65535   "
          f"{w * 65536 // w / w:.1f} codes/px x, {65536 / h:.1f} codes/px y{RESET}")
    print(f"{DIM}  keep your hands off the mouse for ~10s{RESET}\n")

    sw = Sweeper(session, budget=budget)
    results = []
    t0 = time.perf_counter()

    with HardwareWatcher() as hw:
        print(f"{DIM}  watching {len(hw.nodes)} physical input devices for interference{RESET}\n")

        for label, fn in (
            (f"X sweep   (all {w} columns, y={h // 2})", lambda: sw.run_axis("x", h // 2, w, "x")),
            (f"Y sweep   (all {h} rows, x={w // 2})", lambda: sw.run_axis("y", w // 2, h, "y")),
            ("corners   (4)", sw.run_corners),
            (f"random    ({random_n}, seed {seed})", lambda: sw.run_random(random_n, seed)),
            ("repeat    (200x same pixel)", sw.run_repeat),
        ):
            n_before = sw.attempts
            bad = fn()
            n = sw.attempts - n_before
            results.append((label, n, bad))
            tag = f"{GREEN}ok{RESET}" if bad == 0 else f"{RED}{bad} wrong{RESET}"
            print(f"  {label:<40} {n:>6} probes   {tag}")

        touched = hw.touched
        sources = sorted(hw.sources)

    elapsed = time.perf_counter() - t0
    session.move_to_verified(*home)
    session.stop()

    total = sum(n for _, n, _ in results)
    bad = sum(b for _, _, b in results)

    print()
    if touched:
        print(f"  {YELLOW}! physical input detected during the sweep{RESET}")
        print(f"{DIM}    from: {', '.join(sources)}{RESET}")
        print(f"{DIM}    any failures below are probably yours, not the encoder's. "
              f"Re-run without touching the mouse.{RESET}\n")

    print(f"  {total:,} probes in {elapsed:.1f}s  "
          f"({elapsed / total * 1000:.3f} ms/probe)")

    if bad == 0:
        print(f"  {GREEN}{BOLD}0 errors{RESET} — every pixel reachable exactly.\n")
        return 0

    print(f"  {RED}{BOLD}{bad} errors{RESET}\n")
    for want, got in sw.errors[:20]:
        print(f"    wanted {want}  got {got}")
    if len(sw.errors) > 20:
        print(f"    ... and {len(sw.errors) - 20} more")
    print()
    return 1


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--random", type=int, default=5000, help="random probe count")
    ap.add_argument("--seed", type=int, default=1337)
    ap.add_argument("--budget", type=float, default=0.02, help="per-probe verify budget (s)")
    args = ap.parse_args()
    return run(random_n=args.random, seed=args.seed, budget=args.budget)


if __name__ == "__main__":
    sys.exit(main())
