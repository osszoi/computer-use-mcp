"""python3 -m cu.sharetest

Two independent MCP servers, as two Claude Code sessions would be.

Proves the thing that used to fail outright: a second session can look at the
screen at the same time as the first, and can take the driver when the first
goes idle -- without anyone killing a process.
"""

import os
import subprocess
import sys
import time

from .servertest import Client, blocks, images_of, is_error, text_of
from .session import PRODUCT_POINTER, VENDOR

BOLD = "\033[1m"
DIM = "\033[2m"
GREEN = "\033[32m"
RED = "\033[31m"
RESET = "\033[0m"

DEVICES = "/proc/bus/input/devices"


def device_pairs():
    """How many of our virtual pointers exist right now, by vendor id -- the
    name is deliberately borrowed from a real mouse, so it cannot be counted."""
    try:
        with open(DEVICES) as fh:
            blob = fh.read()
    except OSError:
        return 0
    return sum(
        1 for block in blob.split("\n\n")
        if f"Vendor={VENDOR:04x} Product={PRODUCT_POINTER:04x}" in block
    )

class FastClient(Client):
    """A server that hands the driver back after 1s instead of 10."""

    def __enter__(self):
        env = dict(os.environ, CU_IDLE_RELEASE="1", CU_ACQUIRE_TIMEOUT="15")
        self.proc = subprocess.Popen(
            [sys.executable, "-m", "cu.server"],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            text=True, bufsize=1, env=env,
        )
        self.request("initialize", {
            "protocolVersion": "2025-06-18",
            "capabilities": {},
            "clientInfo": {"name": "sharetest", "version": "1"},
        })
        self.notify("notifications/initialized")
        return self


def run():
    results = []

    def check(name, ok, detail=""):
        results.append((name, bool(ok)))
        tag = f"{GREEN}PASS{RESET}" if ok else f"{RED}FAIL{RESET}"
        print(f"  [{tag}] {name}")
        if detail:
            print(f"         {DIM}{detail}{RESET}")

    print(f"\n{BOLD}computer-use :: two sessions sharing one desktop{RESET}\n")

    if device_pairs():
        print(f"  {DIM}note: a driver is already held; results may be skewed{RESET}\n")

    with FastClient() as a, FastClient() as b:
        print(f"{DIM}  session A pid {a.proc.pid}, session B pid {b.proc.pid}{RESET}\n")

        # --- both can start at all ---
        ra = a.request("tools/list")
        rb = b.request("tools/list")
        check("both servers start and list tools",
              len(ra["result"]["tools"]) == 2 and len(rb["result"]["tools"]) == 2,
              "the old behaviour was that the second one could not start")

        # --- looking needs no lease, so it must not contend ---
        ra = a.call("desktop_state", what="windows")
        rb = b.call("desktop_state", what="windows")
        check("both can read desktop state simultaneously",
              not is_error(ra) and not is_error(rb),
              "no driver involved, so no contention")

        ra = a.call("computer", action="screenshot")
        rb = b.call("computer", action="screenshot")
        check("both can screenshot simultaneously",
              len(images_of(ra)) == 1 and len(images_of(rb)) == 1,
              "capture is ffmpeg, not uinput")
        check("no driver was taken just to look",
              device_pairs() == 0,
              f"{device_pairs()} virtual pointer devices exist")

        # --- acting takes the driver ---
        ra = a.call("computer", action="mouse_move", coordinate=[600, 700])
        held_by_a = device_pairs()
        check("A takes the driver when it acts",
              not is_error(ra) and held_by_a == 1,
              f"{held_by_a} device pair while A is acting: "
              f"{text_of(ra).splitlines()[0] if not is_error(ra) else text_of(ra)[:80]}")

        # --- B waits for the handoff rather than failing ---
        t0 = time.perf_counter()
        rb = b.call("computer", action="mouse_move", coordinate=[700, 800])
        waited = time.perf_counter() - t0
        check("B takes over once A goes idle, without anyone being killed",
              not is_error(rb),
              f"waited {waited:.1f}s for the handoff; "
              f"{text_of(rb).splitlines()[0] if not is_error(rb) else text_of(rb)[:110]}")
        check("still only one device pair after the handoff",
              device_pairs() <= 1,
              f"{device_pairs()} pairs -- two would fight over one cursor")

        # --- and back again ---
        ra = a.call("computer", action="mouse_move", coordinate=[650, 750])
        check("A can take it back afterwards", not is_error(ra),
              text_of(ra).splitlines()[0] if not is_error(ra) else text_of(ra)[:110])

        # --- the lease is visible for debugging ---
        rs = a.call("desktop_state", what="status")
        check("lease state is reported in status",
              "driver_lease" in text_of(rs),
              next((l for l in text_of(rs).splitlines() if "driver_lease" in l), "")[:120])

    time.sleep(1.5)
    check("both servers exit cleanly, leaving no devices",
          device_pairs() == 0,
          f"{device_pairs()} left behind")

    passed = sum(1 for _, ok in results if ok)
    total = len(results)
    print()
    if passed == total:
        print(f"  {GREEN}{BOLD}{passed}/{total} checks passed{RESET} — "
              f"sessions share the desktop.\n")
        return 0
    print(f"  {RED}{BOLD}{passed}/{total} checks passed{RESET}\n")
    for name, ok in results:
        if not ok:
            print(f"    {RED}x{RESET} {name}")
    print()
    return 1


def main():
    try:
        return run()
    except Exception as exc:
        print(f"\n{RED}sharetest error:{RESET} {exc}\n", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
