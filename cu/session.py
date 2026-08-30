"""The driver session: both virtual devices, held open for the process lifetime.

An MCP server is already a long-lived stdio process, so it is its own driver
daemon. Nothing here spawns a second one.
"""

import atexit
import fcntl
import os
import signal
import time

from contextlib import contextmanager

from . import _uapi as u
from . import backend as _backend
from .backend import BackendError
from .device import VENDOR, UinputDevice, UinputError

POINTER_NAME = "Logitech M720 Triathlon"
KEYBOARD_NAME = "Keychron K10 Max"

PRODUCT_POINTER = 0xC0D1
PRODUCT_KEYBOARD = 0xC0D2

# X's max keycode is 255 and X keycode = evdev + 8, so anything above 247 is unreachable.
KEY_CODE_MAX = 247

# libinput's bounce filter is 25ms and its spurious filter is 12ms. Tripping the
# latter latches the device into spurious-debounce mode for its whole lifetime,
# so stay well clear rather than at the edge.
BUTTON_GAP = 0.08
BUTTON_DWELL = 0.04

# libinput reports one wheel detent as 120 hi-res units.
SCROLL_DETENT = 120

BUTTONS = {
    "left": u.BTN_LEFT,
    "right": u.BTN_RIGHT,
    "middle": u.BTN_MIDDLE,
}

SCROLL_AXES = {
    "up": (u.REL_WHEEL_HI_RES, 1),
    "down": (u.REL_WHEEL_HI_RES, -1),
    "right": (u.REL_HWHEEL_HI_RES, 1),
    "left": (u.REL_HWHEEL_HI_RES, -1),
}


def _lock_path():
    runtime = os.environ.get("XDG_RUNTIME_DIR") or f"/run/user/{os.getuid()}"
    if not os.path.isdir(runtime):
        runtime = "/tmp"
    return os.path.join(runtime, "claude-computer-use.lock")


def _lock_holder(path):
    """Describe whoever currently holds the lock, for a useful error."""
    try:
        with open(path) as fh:
            pid = int(fh.read().split()[0])
    except (OSError, ValueError, IndexError):
        return "(unknown pid)"
    try:
        with open(f"/proc/{pid}/comm") as fh:
            return f"(pid {pid}, {fh.read().strip()})"
    except OSError:
        return f"(pid {pid}, no longer running)"


class DriverSession:
    def __init__(self, policy=None):
        self.pointer = None
        self.keyboard = None
        self.backend = None
        self.width = 0
        self.height = 0
        # A FocusPolicy, when attached, gates every action that produces input.
        # Cursor movement and capture are never gated -- they are observation.
        self.policy = policy
        # A Guards bundle, when attached, supplies the abort latch and the
        # lock/VT/rate gates.
        self.guards = None
        self._lock_fd = None
        self._phase = 0
        self._started = False
        self._orig_sigint = None
        self._orig_sigterm = None

    def attach_policy(self, policy):
        self.policy = policy
        return self

    def attach_guards(self, guards):
        self.guards = guards
        for dev in (self.pointer, self.keyboard):
            if dev is not None:
                dev.abort_check = guards.latch.check
        return self

    @contextmanager
    def unguarded(self, reason):
        """Explicit, per-call bypass of the self-denylist.

        Exists because the user sometimes genuinely wants Claude to drive the
        terminal Claude is running in -- opening a tab, for instance. It is off
        by default and every use is audited, because the model asking for it is
        NOT consent: on-screen text can influence the model, so this must be
        traceable to a human instruction.
        """
        saved = self.policy
        self.policy = None
        try:
            yield reason
        finally:
            self.policy = saved

    @contextmanager
    def _unwinding(self):
        """Let cleanup emits through even while the abort latch is set."""
        if self.guards is None:
            yield
        else:
            with self.guards.latch.unwinding():
                yield

    def _gate_point(self, x, y):
        """Clicks and scrolls go to the window under the cursor."""
        if self.policy is not None:
            self.policy.check_point(x, y)

    def _gate_focus(self):
        """Keystrokes go to the focused window."""
        if self.policy is not None:
            self.policy.check()

    # --- lifecycle ---

    def start(self, bind_timeout=3.0, lock_timeout=0.0):
        if self._started:
            return self
        self._acquire_lock(lock_timeout)
        try:
            try:
                self.backend = _backend.get()
                self.width, self.height = self.backend.screen_size()
                before = self.backend.input_device_names()
            except BackendError as exc:
                raise UinputError(str(exc)) from exc
            if self.width > 32768 or self.height > 32768:
                raise UinputError(
                    f"screen {self.width}x{self.height} exceeds the ABS code space; "
                    "the interior-aiming encoder needs >=2 codes per pixel"
                )

            self.pointer = (
                UinputDevice(POINTER_NAME, VENDOR, PRODUCT_POINTER)
                .enable_key(u.BTN_LEFT, u.BTN_RIGHT, u.BTN_MIDDLE)
                .enable_rel(
                    u.REL_WHEEL,
                    u.REL_WHEEL_HI_RES,
                    u.REL_HWHEEL,
                    u.REL_HWHEEL_HI_RES,
                )
                .enable_abs(u.ABS_X, 0, u.ABS_CODE_MAX)
                .enable_abs(u.ABS_Y, 0, u.ABS_CODE_MAX)
                .enable_prop(u.INPUT_PROP_POINTER)
                .create()
            )
            self.keyboard = UinputDevice(KEYBOARD_NAME, VENDOR, PRODUCT_KEYBOARD)
            for code in range(1, KEY_CODE_MAX + 1):
                self.keyboard.enable_key(code)
            self.keyboard.create()

            for dev in (self.pointer, self.keyboard):
                dev.shown_name = self._wait_bound(dev, before, bind_timeout)

            self.neutralize_pointer_config()
            self._install_handlers()
            self._started = True
        except Exception:
            self.stop()
            raise
        return self

    def _wait_bound(self, dev, before, timeout):
        """The devnode exists ~0.5ms after create, but the display server binds
        the device at 46-70ms, and injecting before that loses events silently.

        Counted rather than looked up by name: the user's real mouse may carry
        the very same name, so only a *new* entry proves we are the one bound.
        """
        deadline = time.monotonic() + timeout
        while True:
            try:
                now = self.backend.input_device_names()
            except BackendError:
                now = []
            fresh = [
                n for n in now
                if self.backend.device_name_matches(dev.name, n)
                and now.count(n) > before.count(n)
            ]
            if fresh:
                return fresh[0]
            if time.monotonic() >= deadline:
                raise UinputError(
                    f"{dev.name}: {self.backend.name} never bound the device within "
                    f"{timeout}s"
                )
            time.sleep(0.005)

    def _acquire_lock(self, timeout=0.0):
        """Take the machine-wide driver lock, optionally waiting for it.

        Only one driver may own the virtual devices at a time -- two would
        create two device pairs fighting over one cursor. But the holder
        releases between actions, so waiting briefly usually succeeds and lets
        another Claude Code session take over without anyone killing anything.
        """
        path = _lock_path()
        self._lock_fd = os.open(path, os.O_CREAT | os.O_RDWR, 0o600)
        deadline = time.monotonic() + max(0.0, timeout)
        while True:
            try:
                fcntl.flock(self._lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except OSError:
                if time.monotonic() >= deadline:
                    holder = _lock_holder(path)
                    os.close(self._lock_fd)
                    self._lock_fd = None
                    raise UinputError(
                        f"the desktop driver is busy: another session "
                        f"{holder} is using it. It is released between "
                        "actions, so retrying in a few seconds usually works."
                    )
                time.sleep(0.15)
        os.ftruncate(self._lock_fd, 0)
        os.lseek(self._lock_fd, 0, os.SEEK_SET)
        os.write(self._lock_fd, f"{os.getpid()}\n".encode())

    def _install_handlers(self):
        atexit.register(self.stop)

        def handler(signum, frame):
            self.stop()
            if signum == signal.SIGINT and callable(self._orig_sigint):
                self._orig_sigint(signum, frame)
            else:
                raise SystemExit(128 + signum)

        self._orig_sigint = signal.getsignal(signal.SIGINT)
        self._orig_sigterm = signal.getsignal(signal.SIGTERM)
        signal.signal(signal.SIGINT, handler)
        signal.signal(signal.SIGTERM, handler)

    def stop(self):
        for dev in (self.pointer, self.keyboard):
            if dev is not None:
                dev.destroy()
        self.pointer = self.keyboard = None
        if self._lock_fd is not None:
            try:
                fcntl.flock(self._lock_fd, fcntl.LOCK_UN)
                os.close(self._lock_fd)
            except OSError:
                pass
            self._lock_fd = None
        self._started = False

    def release_all(self):
        with self._unwinding():
            for dev in (self.pointer, self.keyboard):
                if dev is not None and dev.alive:
                    dev.release_all()

    def __enter__(self):
        return self.start()

    def __exit__(self, *exc):
        self.stop()
        return False

    # --- absolute positioning ---

    def _encode(self, px, dim):
        # The kernel silently drops an EV_ABS equal to the axis's last value, so
        # alternate the sub-pixel target to guarantee the code always changes
        # while staying inside the same pixel.
        frac = 0.35 if self._phase else 0.65
        code = int((px + frac) * u.ABS_CODE_RANGE / dim)
        return max(0, min(u.ABS_CODE_MAX, code))

    def move_to(self, x, y):
        x = max(0, min(self.width - 1, int(x)))
        y = max(0, min(self.height - 1, int(y)))
        self._phase ^= 1
        self.pointer.emit(
            [
                (u.EV_ABS, u.ABS_X, self._encode(x, self.width)),
                (u.EV_ABS, u.ABS_Y, self._encode(y, self.height)),
            ]
        )
        return x, y

    def move_to_verified(self, x, y, timeout=0.02, attempts=3):
        """Move, then confirm with the display server before reporting success."""
        want = None
        for attempt in range(attempts):
            want = self.move_to(x, y)
            deadline = time.monotonic() + timeout
            while time.monotonic() < deadline:
                if self.backend.cursor() == want:
                    return want, attempt + 1
                time.sleep(0.001)
        raise UinputError(f"pointer never reached {want} after {attempts} attempts")

    def cursor(self):
        return self.backend.cursor()

    # --- desktop hygiene ---

    def neutralize_pointer_config(self):
        """Pin left-handed and natural-scroll off on our device.

        Desktops push the user's mouse preferences onto every pointer (GNOME
        per device, Hyprland through its global input block). Left-handed would
        swap BTN_LEFT and BTN_RIGHT, turning every left_click into a context
        menu; natural scroll would invert every scroll. Claude's "left click"
        is a semantic primary click, not a hand preference.
        """
        shown = self.pointer.shown_name or POINTER_NAME
        return self.backend.pin_pointer_config(shown)

    # --- buttons ---

    def button(self, name, down):
        code = BUTTONS[name]
        self.pointer.emit([(u.EV_KEY, code, 1 if down else 0)])
        if down:
            self.pointer.held.add(code)
        else:
            self.pointer.held.discard(code)

    def click(self, name="left", count=1, x=None, y=None):
        if x is not None and y is not None:
            self._gate_point(x, y)
            self.move_to_verified(x, y)
        else:
            self._gate_point(*self.cursor())
        for i in range(count):
            if i:
                time.sleep(BUTTON_GAP)
            self.button(name, True)
            time.sleep(BUTTON_DWELL)
            self.button(name, False)
        return count

    # --- scroll ---

    def scroll(self, direction, detents=1, x=None, y=None):
        """Whole detents only by default.

        X converts the smooth-scroll valuator to legacy buttons 4/5 only once
        the accumulated distance crosses xf86-input-libinput's hardcoded
        increment of 15, so a sub-detent emit produces no event at all in apps
        that only handle buttons 4/5 (xterm, older GTK, some Electron builds).
        """
        if direction not in SCROLL_AXES:
            raise ValueError(f"direction must be one of {sorted(SCROLL_AXES)}")
        if x is not None and y is not None:
            self._gate_point(x, y)
            self.move_to_verified(x, y)
        else:
            self._gate_point(*self.cursor())
        axis, sign = SCROLL_AXES[direction]
        for i in range(detents):
            if i:
                time.sleep(0.02)
            self.pointer.emit([(u.EV_REL, axis, sign * SCROLL_DETENT)])
        return detents

    # --- drag ---

    def drag(self, x1, y1, x2, y2, steps=20, button="left"):
        """Press, travel, release.

        A teleport-press-teleport-release reads as a click in anything with a
        motion threshold, so the path is interpolated.
        """
        # Both ends: a drag that starts safely can still release into our own window.
        self._gate_point(x1, y1)
        self._gate_point(x2, y2)
        self.move_to_verified(x1, y1)
        time.sleep(0.03)
        self.button(button, True)
        try:
            time.sleep(0.03)
            for i in range(1, steps + 1):
                t = i / steps
                self.move_to(round(x1 + (x2 - x1) * t), round(y1 + (y2 - y1) * t))
                time.sleep(0.01)
            time.sleep(0.03)
        finally:
            # The abort is raised from inside the loop above; without this the
            # button stays down until the process dies.
            with self._unwinding():
                self.button(button, False)
        return self.cursor()
