"""Share one set of virtual devices between several Claude Code sessions.

Only one driver may own the uinput devices at a time -- two would create two
device pairs fighting over a single cursor. But a session only *needs* them
while it is actually clicking or typing, which is a tiny fraction of the time
it spends thinking.

So the devices are taken on demand and given back after a short idle period.
Another session that wants them waits a moment rather than failing, and the
handoff happens without anyone killing a process. Looking at the screen --
screenshots, zoom, window lists -- never touches the lease at all, so any
number of sessions can watch simultaneously.
"""

import threading
import time
from contextlib import contextmanager

from . import config
from .device import UinputError
from .session import DriverSession


def idle_seconds():
    return float(config.get("driver", "idle_release_seconds", 10.0))


def acquire_timeout():
    return float(config.get("driver", "acquire_timeout_seconds", 20.0))


class DriverLease:
    """Owns the DriverSession, but only between the first use and going idle."""

    def __init__(self, policy=None, guards=None, on_acquire=None):
        self.policy = policy
        self.guards = guards
        self.on_acquire = on_acquire
        self._mutex = threading.RLock()
        self._session = None
        self._last_used = 0.0
        self._stop = threading.Event()
        self._watchdog = None
        self.acquisitions = 0

    def start_watchdog(self):
        if self._watchdog is None:
            self._watchdog = threading.Thread(target=self._reap, daemon=True)
            self._watchdog.start()
        return self

    def _reap(self):
        while not self._stop.wait(1.0):
            # Never block: if an action holds the mutex, the driver is in use.
            if not self._mutex.acquire(blocking=False):
                continue
            try:
                if (self._session is not None
                        and time.monotonic() - self._last_used > idle_seconds()):
                    self._release_locked("idle")
            finally:
                self._mutex.release()

    @contextmanager
    def use(self, timeout=None):
        """Hold the driver for the duration of one action."""
        with self._mutex:
            self._acquire_locked(acquire_timeout() if timeout is None else timeout)
            self._last_used = time.monotonic()
            try:
                yield self._session
            finally:
                self._last_used = time.monotonic()

    def _acquire_locked(self, timeout):
        if self._session is not None:
            return self._session
        session = DriverSession(policy=self.policy)
        try:
            session.start(lock_timeout=timeout)
        except UinputError:
            raise
        if self.guards is not None:
            session.attach_guards(self.guards)
        self._session = session
        self.acquisitions += 1
        if self.on_acquire:
            try:
                self.on_acquire(session)
            except Exception:
                pass
        return session

    def _release_locked(self, why):
        if self._session is None:
            return
        try:
            self._session.stop()
        finally:
            self._session = None

    def release(self, why="explicit"):
        with self._mutex:
            self._release_locked(why)

    @property
    def held(self):
        return self._session is not None

    def status(self):
        with self._mutex:
            held = self._session is not None
            idle_for = (time.monotonic() - self._last_used) if self._last_used else None
            return {
                "held": held,
                "idle_for": round(idle_for, 1) if idle_for is not None else None,
                "releases_after": idle_seconds(),
                "acquisitions": self.acquisitions,
            }

    def shutdown(self):
        self._stop.set()
        if self._watchdog is not None:
            self._watchdog.join(timeout=2.0)
            self._watchdog = None
        self.release("shutdown")
