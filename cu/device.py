"""A single virtual input device backed by /dev/uinput."""

import fcntl
import glob
import os
import struct
import subprocess
import time

from . import _uapi as u


class UinputError(RuntimeError):
    pass


class UinputDevice:
    def __init__(self, name, vendor, product, version=1, bustype=u.BUS_USB):
        if len(name.encode()) >= u.UINPUT_MAX_NAME_SIZE:
            raise ValueError(f"device name too long: {name!r}")
        self.name = name
        self.vendor = vendor
        self.product = product
        self.version = version
        self.bustype = bustype

        self._fd = None
        self._evbits = set()
        self._keys = []
        self._rels = []
        self._abs = []
        self._props = []

        self.held = set()
        self.sysname = None
        self.evdev_path = None
        # Called before every write. Raises to abort an in-flight sequence.
        self.abort_check = None

    # --- declaration, all before create() ---

    def enable_key(self, *codes):
        self._evbits.add(u.EV_KEY)
        self._keys.extend(codes)
        return self

    def enable_rel(self, *codes):
        self._evbits.add(u.EV_REL)
        self._rels.extend(codes)
        return self

    def enable_abs(self, code, minimum, maximum, fuzz=0, flat=0, resolution=0):
        self._evbits.add(u.EV_ABS)
        self._abs.append((code, (0, minimum, maximum, fuzz, flat, resolution)))
        return self

    def enable_prop(self, *props):
        self._props.extend(props)
        return self

    # --- lifecycle ---

    def create(self):
        if self._fd is not None:
            raise UinputError(f"{self.name}: already created")
        try:
            self._fd = os.open(u.UINPUT_PATH, os.O_WRONLY | os.O_NONBLOCK)
        except PermissionError as exc:
            raise UinputError(
                f"cannot open {u.UINPUT_PATH}: {exc}. On this machine the uaccess ACL "
                "is granted by a udev rule; run `install/install-udev-rule.sh` (needs sudo)."
            ) from exc

        self._evbits.add(u.EV_SYN)
        for ev in sorted(self._evbits):
            fcntl.ioctl(self._fd, u.UI_SET_EVBIT, ev)
        for code in self._keys:
            fcntl.ioctl(self._fd, u.UI_SET_KEYBIT, code)
        for code in self._rels:
            fcntl.ioctl(self._fd, u.UI_SET_RELBIT, code)
        for prop in self._props:
            fcntl.ioctl(self._fd, u.UI_SET_PROPBIT, prop)
        for code, info in self._abs:
            fcntl.ioctl(self._fd, u.UI_SET_ABSBIT, code)
            fcntl.ioctl(
                self._fd,
                u.UI_ABS_SETUP,
                struct.pack(u.ABS_SETUP_FMT, code, 0, *info),
            )

        fcntl.ioctl(
            self._fd,
            u.UI_DEV_SETUP,
            struct.pack(
                u.SETUP_FMT,
                self.bustype,
                self.vendor,
                self.product,
                self.version,
                self.name.encode(),
                0,
            ),
        )
        fcntl.ioctl(self._fd, u.UI_DEV_CREATE)

        self.sysname = self._read_sysname()
        self.evdev_path = self._wait_for_devnode()
        return self

    def _read_sysname(self):
        buf = bytearray(64)
        fcntl.ioctl(self._fd, u.UI_GET_SYSNAME(64), buf)
        return buf.split(b"\0", 1)[0].decode()

    def _wait_for_devnode(self, timeout=2.0):
        pattern = f"/sys/devices/virtual/input/{self.sysname}/event*"
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            matches = glob.glob(pattern)
            if matches:
                return f"/dev/input/{os.path.basename(matches[0])}"
            time.sleep(0.002)
        raise UinputError(f"{self.name}: evdev node never appeared under {pattern}")

    def wait_until_bound_by_x(self, timeout=3.0):
        """The devnode exists ~0.5ms after create, but X binds at 46-70ms.

        Injecting before X binds loses events silently, so poll for the real thing.
        """
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            try:
                out = subprocess.run(
                    ["xinput", "list", "--name-only"],
                    capture_output=True,
                    text=True,
                    timeout=2,
                ).stdout
            except (OSError, subprocess.SubprocessError):
                return False
            if self.name in out.splitlines():
                return True
            time.sleep(0.005)
        return False

    def destroy(self):
        if self._fd is None:
            return
        # Teardown must never be blocked by an abort latch.
        self.abort_check = None
        try:
            self.release_all()
        except OSError:
            pass
        try:
            fcntl.ioctl(self._fd, u.UI_DEV_DESTROY)
        except OSError:
            pass
        try:
            os.close(self._fd)
        finally:
            self._fd = None

    # --- emitting ---

    @property
    def alive(self):
        return self._fd is not None

    def emit(self, events, syn=True):
        if self._fd is None:
            raise UinputError(f"{self.name}: device is not open")
        if self.abort_check is not None:
            self.abort_check()
        buf = bytearray()
        for etype, code, value in events:
            buf += u.pack_event(etype, code, value)
        if syn:
            buf += u.pack_event(u.EV_SYN, u.SYN_REPORT, 0)
        if buf:
            os.write(self._fd, bytes(buf))

    def emit_batches(self, batches):
        """Each batch is a list of events terminated by its own SYN_REPORT.

        Without the trailing SYN an event sits buffered and is misattributed to
        whatever syncs next.
        """
        if self._fd is None:
            raise UinputError(f"{self.name}: device is not open")
        if self.abort_check is not None:
            self.abort_check()
        buf = bytearray()
        for batch in batches:
            if not batch:
                continue
            for etype, code, value in batch:
                buf += u.pack_event(etype, code, value)
            buf += u.pack_event(u.EV_SYN, u.SYN_REPORT, 0)
        if buf:
            os.write(self._fd, bytes(buf))

    def key(self, code, down):
        self.emit([(u.EV_KEY, code, 1 if down else 0)])
        if down:
            self.held.add(code)
        else:
            self.held.discard(code)

    def tap(self, code, dwell=0.04):
        self.key(code, True)
        time.sleep(dwell)
        self.key(code, False)

    def release_all(self):
        if not self.held:
            return
        self.emit([(u.EV_KEY, code, 0) for code in sorted(self.held)])
        self.held.clear()

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.destroy()
        return False
