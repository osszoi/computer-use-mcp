"""python3 -m cu.proof

Demonstrates that input is injected at the kernel, not at the X server.

The asymmetry is structural: XTEST injects inside the X server, downstream of
libinput, so XTEST motion can never appear in libinput's event stream. Ours
enters at the kernel and traverses kernel -> libinput -> X -> app.

Doubles as the permissions regression test for the day the /dev/uinput ACL
disappears.
"""

import re
import subprocess
import sys
import threading
import time

from .device import UinputError
from .session import DriverSession, POINTER_NAME

N_MOVES = 12
XTEST_POINTER = "Virtual core XTEST pointer"

LINE_RE = re.compile(r"^\W*(event\d+)\s+([A-Z_]+)")

BOLD = "\033[1m"
DIM = "\033[2m"
GREEN = "\033[32m"
RED = "\033[31m"
RESET = "\033[0m"


class Capture:
    def __init__(self):
        self.lines = []
        self.proc = None
        self._thread = None

    def __enter__(self):
        self.proc = subprocess.Popen(
            ["libinput", "debug-events"],
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
            bufsize=1,
        )
        self._thread = threading.Thread(target=self._pump, daemon=True)
        self._thread.start()
        return self

    def _pump(self):
        for line in self.proc.stdout:
            self.lines.append(line.rstrip("\n"))

    def mark(self):
        return len(self.lines)

    def since(self, mark):
        return self.lines[mark:]

    def __exit__(self, *exc):
        if self.proc and self.proc.poll() is None:
            self.proc.terminate()
            try:
                self.proc.wait(timeout=2)
            except subprocess.TimeoutExpired:
                self.proc.kill()
        return False


def parse(lines):
    for line in lines:
        m = LINE_RE.match(line)
        if m:
            yield m.group(1), m.group(2), line


def motion_events(lines, include=None, exclude=frozenset()):
    hits = []
    for dev, kind, _ in parse(lines):
        if not kind.startswith("POINTER_MOTION"):
            continue
        if dev in exclude:
            continue
        if include is None or dev == include:
            hits.append((dev, kind))
    return hits


def device_nodes(lines):
    """event node -> name, from the DEVICE_ADDED enumeration."""
    found = {}
    for dev, kind, line in parse(lines):
        if kind == "DEVICE_ADDED":
            found[dev] = line.split("DEVICE_ADDED", 1)[1].strip()
    return found


def props(device_name):
    try:
        out = subprocess.run(
            ["xinput", "list-props", device_name],
            capture_output=True,
            text=True,
            timeout=5,
        )
    except (OSError, subprocess.SubprocessError):
        return ""
    return out.stdout if out.returncode == 0 else ""


def run():
    results = []

    def check(name, ok, detail=""):
        results.append((name, bool(ok), detail))
        tag = f"{GREEN}PASS{RESET}" if ok else f"{RED}FAIL{RESET}"
        print(f"  [{tag}] {name}")
        if detail:
            print(f"         {DIM}{detail}{RESET}")
        return ok

    print(f"\n{BOLD}computer-use :: driver-level injection proof{RESET}\n")

    session = DriverSession()
    session.start()
    node = session.pointer.evdev_path.rsplit("/", 1)[-1]

    print(f"{DIM}  pointer  {session.pointer.name}{RESET}")
    print(f"{DIM}           {session.pointer.evdev_path}  (sysfs {session.pointer.sysname}){RESET}")
    print(f"{DIM}  keyboard {session.keyboard.name}{RESET}")
    print(f"{DIM}           {session.keyboard.evdev_path}  (sysfs {session.keyboard.sysname}){RESET}")
    print(f"{DIM}  screen   {session.width}x{session.height}{RESET}\n")

    home = session.cursor()
    try:
        with Capture() as cap:
            time.sleep(1.0)

            # Your real mouse also emits POINTER_MOTION. Enumerate the hardware
            # up front so a hand on the desk cannot be mistaken for XTEST.
            nodes = device_nodes(cap.lines)
            hardware = {d for d in nodes if d != node}

            print(f"{BOLD}  Phase A — XTEST via xdotool{RESET}")
            mark = cap.mark()
            xtest_moved = 0
            for _ in range(N_MOVES // 2):
                before = session.cursor()
                subprocess.run(["xdotool", "mousemove_relative", "--", "4", "0"], check=False)
                time.sleep(0.05)
                if session.cursor() != before:
                    xtest_moved += 1
                subprocess.run(["xdotool", "mousemove_relative", "--", "-4", "0"], check=False)
                time.sleep(0.05)
            time.sleep(0.5)
            phase_a = cap.since(mark)
            ghost_hits = motion_events(phase_a, exclude=hardware)
            human_a = motion_events(phase_a, exclude={node})

            print(f"{BOLD}  Phase B — our kernel device{RESET}")
            mark = cap.mark()
            base_x, base_y = session.cursor()
            for i in range(N_MOVES):
                dx = 4 if i % 2 == 0 else -4
                session.move_to(base_x + dx, base_y)
                time.sleep(0.05)
            time.sleep(0.5)
            uinput_hits = motion_events(cap.since(mark), include=node)

            added = [ln for ln in cap.lines if "DEVICE_ADDED" in ln and POINTER_NAME in ln]

        print()
        if human_a:
            print(
                f"{DIM}  (note: {len(human_a)} motion events from your physical mouse "
                f"during phase A -- excluded, they are real hardware){RESET}"
            )
        check(
            f"xdotool/XTEST really does move the cursor ({xtest_moved}/{N_MOVES // 2})",
            xtest_moved == N_MOVES // 2,
            "confirms phase A is a working injector, not a no-op",
        )
        check(
            f"...yet libinput never sees it ({len(ghost_hits)} events, want 0)",
            len(ghost_hits) == 0,
            "XTEST injects inside the X server, downstream of libinput",
        )
        check(
            f"our motion reaches libinput ({len(uinput_hits)} events, want {N_MOVES})",
            len(uinput_hits) == N_MOVES,
            f"all attributed to {node}"
            + (f"  kind={uinput_hits[0][1]}" if uinput_hits else ""),
        )
        check(
            "libinput enumerates our device",
            bool(added),
            added[0].strip() if added else "no DEVICE_ADDED line for our pointer",
        )

        ours = props(POINTER_NAME)
        theirs = props(XTEST_POINTER)
        check(
            "XTEST device self-identifies as synthetic",
            "XTEST Device" in theirs,
            "xinput list-props 'Virtual core XTEST pointer' contains 'XTEST Device'",
        )
        check(
            "our device carries no XTEST marker",
            "XTEST Device" not in ours and bool(ours),
            "ours is a real slave device, not the X pseudo-device",
        )
        n_libinput = sum(1 for ln in ours.splitlines() if "libinput" in ln)
        check(
            f"our device is driven by the libinput X driver ({n_libinput} properties)",
            n_libinput > 0,
            "XTEST has none; a real evdev device has many",
        )
        check(
            "our device has NO pointer acceleration",
            "Accel Profile Enabled" not in ours,
            "absolute devices bypass acceleration entirely -- this absence is the point",
        )
        check(
            "our device exposes absolute axes",
            "Coordinate Transformation Matrix" in ours,
            "present on absolute pointers, absent on XTEST",
        )

        try:
            with open("/proc/bus/input/devices") as fh:
                blob = fh.read()
        except OSError:
            blob = ""
        check(
            "our device is a real kernel input device",
            POINTER_NAME in blob,
            "listed in /proc/bus/input/devices alongside your Keychron and M720",
        )

    finally:
        try:
            session.move_to_verified(*home)
        except Exception:
            pass
        session.stop()

    passed = sum(1 for _, ok, _ in results if ok)
    total = len(results)
    print()
    if passed == total:
        print(f"  {GREEN}{BOLD}{passed}/{total} checks passed{RESET} — input is driver-level.\n")
        return 0
    print(f"  {RED}{BOLD}{passed}/{total} checks passed{RESET}\n")
    for name, ok, _ in results:
        if not ok:
            print(f"    {RED}x{RESET} {name}")
    print()
    return 1


def main():
    try:
        return run()
    except UinputError as exc:
        print(f"\n{RED}driver error:{RESET} {exc}\n", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
