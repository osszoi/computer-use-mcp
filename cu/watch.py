"""Watch the real input devices.

Reading /dev/input/event* works unprivileged because the nodes are root:input
0660 and the user is in the input group. Used here to tell "our encoder missed"
from "a human hand moved the cursor"; it is also the mechanism S6's
touch-to-abort latch is built on.
"""

import os
import select
import struct
import threading

from . import _uapi as u
from .device import VENDOR

DEVICES_PATH = "/proc/bus/input/devices"


def real_input_nodes(exclude_names=(), exclude_vendors=(VENDOR,)):
    """event nodes of physical devices, skipping our own virtual ones.

    Ours are told apart by vendor id, never by name: they may deliberately carry
    the same name as the user's real mouse.
    """
    try:
        with open(DEVICES_PATH) as fh:
            blob = fh.read()
    except OSError:
        return []

    nodes = []
    for block in blob.split("\n\n"):
        if not block.strip():
            continue
        name = ""
        handlers = ""
        vendor = None
        for line in block.splitlines():
            if line.startswith('N: Name="'):
                name = line[9:].rstrip('"')
            elif line.startswith("H: Handlers="):
                handlers = line[12:]
            elif line.startswith("I: "):
                for field in line[3:].split():
                    if field.startswith("Vendor="):
                        try:
                            vendor = int(field[7:], 16)
                        except ValueError:
                            pass
        if not name or any(x in name for x in exclude_names):
            continue
        if vendor in exclude_vendors:
            continue
        for token in handlers.split():
            if token.startswith("event"):
                path = f"/dev/input/{token}"
                if os.access(path, os.R_OK):
                    nodes.append((path, name))
                break
    return nodes


class HardwareWatcher:
    """Counts events coming from physical input devices, in the background."""

    def __init__(self, exclude_names=()):
        self.nodes = real_input_nodes(exclude_names)
        self.events = 0
        self.sources = set()
        self._fds = []
        self._stop = threading.Event()
        self._thread = None

    def __enter__(self):
        for path, name in self.nodes:
            try:
                self._fds.append((os.open(path, os.O_RDONLY | os.O_NONBLOCK), name))
            except OSError:
                pass
        self._thread = threading.Thread(target=self._pump, daemon=True)
        self._thread.start()
        return self

    def _pump(self):
        fdmap = {fd: name for fd, name in self._fds}
        while not self._stop.is_set():
            if not fdmap:
                return
            try:
                ready, _, _ = select.select(list(fdmap), [], [], 0.1)
            except (OSError, ValueError):
                return
            for fd in ready:
                try:
                    data = os.read(fd, u.EVENT_SIZE * 64)
                except (BlockingIOError, OSError):
                    continue
                for off in range(0, len(data) - u.EVENT_SIZE + 1, u.EVENT_SIZE):
                    _, _, etype, _, _ = struct.unpack(
                        u.EVENT_FMT, data[off : off + u.EVENT_SIZE]
                    )
                    if etype in (u.EV_KEY, u.EV_REL, u.EV_ABS):
                        self.events += 1
                        self.sources.add(fdmap[fd])

    @property
    def touched(self):
        return self.events > 0

    def reset(self):
        self.events = 0
        self.sources = set()

    def __exit__(self, *exc):
        self._stop.set()
        if self._thread:
            self._thread.join(timeout=1.0)
        for fd, _ in self._fds:
            try:
                os.close(fd)
            except OSError:
                pass
        self._fds = []
        return False
