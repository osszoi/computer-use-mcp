"""python3 -m cu.typespeed [WPM]

Types a sample passage at a given words-per-minute into a scratch window, then
reports the rate actually achieved.

WPM uses the standard typing-test definition -- one word is five characters,
spaces included -- so a score from an online test can be used directly:

    python3 -m cu.typespeed 78

Set it permanently with the CU_WPM environment variable.
"""

import argparse
import os
import sys
import tempfile
import time

from .focus import FocusPolicy, activate
from . import config
from .keyboard import (
    CHARS_PER_WORD,
    Keyboard,
    default_wpm,
    wpm_to_interval,
)
from .selftest import Scratch
from .session import DriverSession

SAMPLE = (
    "The quick brown fox jumps over the lazy dog while the "
    "keyboard driver writes every character through the kernel."
)

BOLD = "\033[1m"
DIM = "\033[2m"
GREEN = "\033[32m"
RESET = "\033[0m"


def run(wpm, text=SAMPLE, jitter=0.0):
    interval = wpm_to_interval(wpm)
    print(f"\n{BOLD}computer-use :: typing speed{RESET}\n")
    print(f"  target        {wpm:g} WPM")
    print(f"{DIM}  interval      {interval * 1000:.1f} ms between characters{RESET}")
    print(f"{DIM}  definition    {CHARS_PER_WORD} characters = 1 word (typing-test standard){RESET}")
    print(f"{DIM}  sample        {len(text)} characters, "
          f"{len(text) / CHARS_PER_WORD:.1f} words{RESET}\n")

    session = DriverSession(policy=FocusPolicy())
    session.start()
    kb = Keyboard(session, wpm=wpm)
    path = tempfile.mktemp(prefix="cu-typespeed-", suffix=".txt")
    try:
        with Scratch(
            session.width // 2 - 420, session.height // 2 - 200,
            cols=94, rows=12, title="cu-typespeed", body=f"cat > {path}",
        ) as scratch:
            activate(scratch.wid)
            time.sleep(0.4)
            stats = kb.type_text(text, wpm=wpm, jitter=jitter)
            kb.key("Return")
            time.sleep(0.2)
            kb.key("ctrl+d")
            time.sleep(0.4)
            got = ""
            if os.path.exists(path):
                with open(path, encoding="utf-8", errors="replace") as fh:
                    got = fh.read()
    finally:
        kb.close()
        session.stop()
        try:
            os.unlink(path)
        except OSError:
            pass

    exact = got.rstrip("\n") == text
    print(f"  achieved      {GREEN}{stats['wpm']:g} WPM{RESET} "
          f"({stats['seconds']:g}s for {stats['typed']} characters)")
    print(f"  accuracy      {'byte-exact' if exact else 'MISMATCH'}")
    if not exact:
        print(f"{DIM}    wanted {text[:60]!r}{RESET}")
        print(f"{DIM}    got    {got[:60]!r}{RESET}")
    print()
    print(f"{DIM}  Set it permanently:  {config.config_path()}  ->  [typing] wpm = {wpm:g}{RESET}")
    print(f"{DIM}  Or for one session:  export CU_WPM={wpm:g}{RESET}")
    print(f"{DIM}  Current default:     {default_wpm():g} WPM "
          f"({config.source_of('typing', 'wpm')}){RESET}\n")
    return 0 if exact else 1


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("wpm", nargs="?", type=float, default=None,
                    help="words per minute (default: from config.toml)")
    ap.add_argument("--text", default=SAMPLE, help="passage to type")
    ap.add_argument("--jitter", type=float, default=0.0,
                    help="randomise each interval by +/- this fraction, e.g. 0.25")
    ap.add_argument("--table", action="store_true",
                    help="just print the WPM/interval reference table")
    args = ap.parse_args()

    if args.table:
        print(f"\n{BOLD}WPM -> interval{RESET}   ({CHARS_PER_WORD} chars per word)\n")
        for w in (20, 40, 60, 80, 100, 120, 150, 200, 300, 500, 1000):
            print(f"  {w:>5} WPM   {wpm_to_interval(w) * 1000:>7.1f} ms/char"
                  f"   {w * CHARS_PER_WORD / 60:>6.1f} chars/s")
        print(f"\n{DIM}  Human average is around 40 WPM; a fast typist 90-120.{RESET}\n")
        return 0

    return run(args.wpm if args.wpm is not None else default_wpm(),
               args.text, args.jitter)


if __name__ == "__main__":
    sys.exit(main())
