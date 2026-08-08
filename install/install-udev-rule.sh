#!/usr/bin/env bash
# Installs the uinput uaccess rule. Needs root; run it yourself.
#
#   sudo ./install/install-udev-rule.sh
#
# Safe to re-run. Does not require a reboot or a logout.
set -euo pipefail

SRC="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/99-claude-uinput.rules"
DEST=/etc/udev/rules.d/99-claude-uinput.rules

if [[ $EUID -ne 0 ]]; then
  echo "error: needs root -- run: sudo $0" >&2
  exit 1
fi

TARGET_USER="${SUDO_USER:-}"
if [[ -z "$TARGET_USER" ]]; then
  echo "error: cannot tell who you are (SUDO_USER unset). Run via sudo, not as a root login." >&2
  exit 1
fi

install -m 0644 "$SRC" "$DEST"
echo "installed $DEST"

udevadm control --reload-rules
udevadm trigger --subsystem-match=misc --sysname-match=uinput
udevadm settle --timeout=5 || true
echo "udev rules reloaded"
echo

if getfacl -p /dev/uinput 2>/dev/null | grep -q "^user:${TARGET_USER}:rw-"; then
  acl_ok=1
else
  acl_ok=0
fi

if sudo -u "$TARGET_USER" python3 -c \
     "import os; os.close(os.open('/dev/uinput', os.O_WRONLY|os.O_NONBLOCK))" 2>/dev/null; then
  open_ok=1
else
  open_ok=0
fi

if [[ $acl_ok -eq 1 && $open_ok -eq 1 ]]; then
  echo "OK  ${TARGET_USER} has the uaccess ACL on /dev/uinput and can open it."
  echo "    Nothing else to do. Verify the driver with:  python3 -m cu.proof"
  exit 0
fi

echo "PROBLEM  /dev/uinput is not usable by ${TARGET_USER}:" >&2
[[ $acl_ok -eq 0 ]] && echo "  - no 'user:${TARGET_USER}:rw-' entry in the ACL" >&2
[[ $open_ok -eq 0 ]] && echo "  - opening the device failed" >&2
echo >&2
echo "current state:" >&2
ls -l /dev/uinput >&2
getfacl -p /dev/uinput 2>/dev/null | grep -E '^(user|group|mask):' >&2
echo >&2
echo "The uaccess ACL is granted to the ACTIVE seat session. If you are on a" >&2
echo "remote/SSH session or fast-user-switched, log in locally and re-run." >&2
exit 1
