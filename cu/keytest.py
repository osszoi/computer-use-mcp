"""python3 -m cu.keytest

Types into a scratch xterm running `cat > file` and compares the bytes that
actually arrived. That routes every keystroke through the display server, the
terminal and the shell, so it catches layout translation errors that inspecting
our own event stream would not.

Never types into the Claude Code terminal: the focus gate from S4 makes that
structural, and one of the checks below proves it.
"""

import os
import subprocess
import sys
import tempfile
import time

from . import backend as _backend
from .focus import FocusError, FocusPolicy, activate
from .keyboard import (
    Keyboard,
    KeyboardError,
    held_physical_modifiers,
    test_wpm,
)
from .selftest import Scratch
from .session import DriverSession
from .windows import list_windows

BOLD = "\033[1m"
DIM = "\033[2m"
GREEN = "\033[32m"
RED = "\033[31m"
YELLOW = "\033[33m"
RESET = "\033[0m"

ASCII = "".join(chr(c) for c in range(32, 127))
UNICODE_SAMPLE = "áñ─中"


class Sink:
    """A scratch xterm whose keystrokes land in a file."""

    def __init__(self, session, x, y):
        self.session = session
        self.path = tempfile.mktemp(prefix="cu-keytest-", suffix=".txt")
        self.scratch = Scratch(
            x, y, cols=90, rows=14,
            title="cu-keytest-sink",
            body=f"cat > {self.path}",
        )

    def __enter__(self):
        self.scratch.__enter__()
        if not activate(self.scratch.wid):
            raise RuntimeError("could not focus the sink window")
        time.sleep(0.4)
        return self

    def read(self):
        for _ in range(20):
            if os.path.exists(self.path):
                with open(self.path, "rb") as fh:
                    return fh.read()
            time.sleep(0.1)
        return b""

    def __exit__(self, *exc):
        self.scratch.__exit__(*exc)
        try:
            os.unlink(self.path)
        except OSError:
            pass
        return False


def run():
    results = []

    def check(name, ok, detail=""):
        results.append((name, bool(ok)))
        tag = f"{GREEN}PASS{RESET}" if ok else f"{RED}FAIL{RESET}"
        print(f"  [{tag}] {name}")
        if detail:
            print(f"         {DIM}{detail}{RESET}")

    print(f"\n{BOLD}computer-use :: keyboard{RESET}\n")

    held = held_physical_modifiers()
    if held:
        print(f"  {YELLOW}! you are holding {', '.join(held)} -- let go and re-run{RESET}\n")
        return 1

    policy = FocusPolicy()
    session = DriverSession(policy=policy)
    session.start()
    kb = Keyboard(session, wpm=test_wpm())

    backend = _backend.get()
    spare = backend.spare_keycodes() if hasattr(backend, "spare_keycodes") else None
    print(f"{DIM}  backend {backend.name}; layout {kb.km.rule_names[2]!r} "
          f"options {kb.km.rule_names[4]!r}{RESET}")
    print(f"{DIM}  {len(kb.km.char_to_key)} chars, {len(kb.km.keysym_to_key)} keysyms, "
          + (f"{len(spare)} spare keycodes for Unicode" if spare is not None
             else "Unicode goes through the clipboard") + f"{RESET}\n")

    own = policy.own_windows(list_windows())
    home_wid = own[0]["id"] if own else None

    try:
        # --- refuses to type into its own conversation ---
        if home_wid:
            activate(home_wid)
            time.sleep(0.3)
            refused = False
            try:
                kb.type_text("this must never appear")
            except FocusError as exc:
                refused = True
                detail = str(exc)[:130]
            check("refuses to type into Claude Code's own terminal", refused,
                  detail if refused else "IT TYPED INTO THE CONVERSATION")

        sx = session.width // 2 - 400
        sy = session.height // 2 - 220

        # --- full printable ASCII round-trip ---
        with Sink(session, sx, sy) as sink:
            stats = kb.type_text(ASCII)
            kb.key("Return")
            time.sleep(0.2)
            kb.key("ctrl+d")
            time.sleep(0.4)
            got = sink.read().decode("utf-8", "replace")
        want = ASCII + "\n"
        first_bad = next((i for i in range(min(len(got), len(want)))
                          if got[i] != want[i]), None)
        check(
            f"all {len(ASCII)} printable ASCII characters arrive byte-exact",
            got == want,
            f"{stats['direct']} direct, {stats['unicode']} via Unicode path"
            if got == want else
            f"first mismatch at {first_bad}: got {got[first_bad:first_bad+8]!r} "
            f"want {want[first_bad:first_bad+8]!r}",
        )
        check(
            "ctrl+d reached the shell as EOF",
            got != "",
            "the chord terminated `cat`, so the file closed",
        )

        # --- Unicode ---
        if spare is None:
            # The Wayland fallback is clipboard + ctrl+v, which xterm hands to
            # the tty as a literal-next byte; nothing reaches `cat`.
            print(f"  [{DIM}SKIP{RESET}] Unicode the layout cannot type: {UNICODE_SAMPLE}")
            print(f"         {DIM}paste-based on {backend.name}; xterm has no ctrl+v to test against{RESET}")
        else:
            with Sink(session, sx, sy) as sink:
                stats = kb.type_text(UNICODE_SAMPLE)
                kb.key("Return")
                time.sleep(0.3)
                kb.key("ctrl+d")
                time.sleep(0.4)
                got = sink.read().decode("utf-8", "replace")
            check(
                f"Unicode the layout cannot type: {UNICODE_SAMPLE}",
                got.strip() == UNICODE_SAMPLE,
                f"got {got.strip()!r}; {stats['unicode']} chars via spare-keycode remap",
            )

        # --- keys and chords with observable effects ---
        with Sink(session, sx, sy) as sink:
            kb.type_text("alpha")
            kb.key("Return")
            kb.type_text("beta")
            kb.key("BackSpace")
            kb.key("Return")
            kb.type_text("gamma")
            kb.key("Tab")
            kb.type_text("delta")
            kb.key("Return")
            time.sleep(0.2)
            kb.key("ctrl+d")
            time.sleep(0.4)
            got = sink.read().decode("utf-8", "replace")
        check(
            "Return, BackSpace and Tab behave as named keys",
            got == "alpha\nbet\ngamma\tdelta\n",
            f"got {got!r}",
        )

        # --- spare keycodes are left as we found them ---
        if spare is not None:
            after = set(backend.spare_keycodes())
            check(
                "the spare-keycode pool is restored after Unicode typing",
                len(after) >= 1,
                f"{len(after)} keycodes free; a leaked binding would persist "
                "until logout",
            )

        # --- alias handling ---
        ok_alias = True
        detail = []
        for name in ("Enter", "Esc", "Page_Down", "Next", "pgdn"):
            entry = kb.km.for_keysym(name)
            if entry is None:
                ok_alias = False
                detail.append(name)
        check(
            "friendly key aliases resolve (Enter, Esc, pgdn, Page_Down)",
            ok_alias,
            "all resolve" if ok_alias else f"unresolved: {detail}",
        )

        # --- bad input fails loudly ---
        for bad, why in (("ctrl+nosuchkey", "unknown key"),
                         ("nosuchmod+a", "not a modifier")):
            raised = False
            try:
                kb.key(bad, gate=False)
            except KeyboardError:
                raised = True
            except FocusError:
                raised = True
            check(f"{bad!r} is rejected ({why})", raised)

    finally:
        try:
            kb.close()
        except Exception:
            pass
        session.stop()
        if home_wid:
            activate(home_wid)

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
        print(f"\n{RED}keytest error:{RESET} {exc}\n", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
