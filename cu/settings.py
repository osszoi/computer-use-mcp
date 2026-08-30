"""python3 -m cu.settings

Shows the settings in effect and where each one came from.
"""

import os
import sys

from . import backend as _backend
from . import config
from .keyboard import CHARS_PER_WORD, wpm_to_interval

BOLD = "\033[1m"
DIM = "\033[2m"
GREEN = "\033[32m"
RESET = "\033[0m"


def main():
    path = config.config_path()
    loaded = config.load()

    print(f"\n{BOLD}computer-use :: settings{RESET}\n")
    exists = path.exists()
    print(f"  config file   {path}")
    print(f"                {GREEN + 'found' + RESET if exists else DIM + 'not present, using defaults' + RESET}")
    print(f"{DIM}  precedence    argument > environment > config file > built-in{RESET}")
    try:
        name = _backend.detect_name()
        how = "CU_BACKEND" if os.environ.get("CU_BACKEND") else "detected from the environment"
        print(f"  display       {name}  {DIM}{how}{RESET}\n")
    except _backend.BackendError as exc:
        print(f"  display       {DIM}unsupported: {exc}{RESET}\n")

    for section in sorted(loaded):
        print(f"  {BOLD}[{section}]{RESET}")
        for key in sorted(loaded[section]):
            value = loaded[section][key]
            src = config.source_of(section, key)
            print(f"    {key:<20} {str(value):<12} {DIM}{src}{RESET}")
        print()

    wpm = float(loaded["typing"]["wpm"])
    print(f"{DIM}  Typing at {wpm:g} WPM = {wpm_to_interval(wpm) * 1000:.1f} ms per character "
          f"({CHARS_PER_WORD} chars per word).{RESET}")
    print(f"{DIM}  Edit {path} to change it, or set CU_WPM.{RESET}")
    print(f"{DIM}  Check it feels right:  python3 -m cu.typespeed {wpm:g}{RESET}\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
