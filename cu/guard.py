"""Guards: abort latch, screen lock, VT, rate caps, secret scan, audit log.

The abort latch is the load-bearing one. Any physical input aborts an in-flight
sequence, checked between emitted events so a drag stops mid-motion and a typed
string stops mid-word.

The subtle part is unwinding. Aborting while BTN_LEFT is down means the button
must still be released -- and the release is itself an emit, so a naive latch
blocks its own cleanup and leaks a held button until the process dies. Hence
`unwinding()`, a thread-local depth counter that lets cleanup emits through
while everything else stays refused.
"""

import json
import os
import re
import subprocess
import threading
import time
from contextlib import contextmanager
from pathlib import Path

from . import backend as _backend
from . import config
from .watch import HardwareWatcher

STATE_DIR = Path(
    os.environ.get("XDG_STATE_HOME") or Path.home() / ".local" / "state"
) / "computer-use"


class AbortError(RuntimeError):
    pass


class GuardError(RuntimeError):
    pass


# --------------------------------------------------------------------------
# abort latch
# --------------------------------------------------------------------------


class AbortLatch:
    """Tripped by physical input; blocks emits until the desk goes quiet again.

    Auto-clearing matters: aborting only the current action lets the model retry
    straight into the same runaway, but demanding a manual re-arm after every
    accidental brush would be unusable. So it stays latched while you are still
    touching things and releases itself once you stop.
    """

    def __init__(self, quiet_period=None, hard_after=None, clock=None, carry_on=None):
        cfg_quiet = config.get("guards", "abort_quiet_seconds", 3.0)
        cfg_hard = config.get("guards", "hard_latch_after", 3)
        self.quiet_period = float(quiet_period if quiet_period is not None else cfg_quiet)
        self.hard_after = int(hard_after if hard_after is not None else cfg_hard)
        # the user asked for it to go on by itself after they touch something
        self.carry_on = bool(config.get("guards", "carry_on_after_touch", False) if carry_on is None else carry_on)
        # Injectable so tests do not race the wall clock.
        self._clock = clock or time.monotonic

        self._lock = threading.Lock()
        self._latched = False
        self._hard = False
        self._reason = ""
        self._last_touch = 0.0
        self._trips = 0
        self._local = threading.local()
        self._cancelled = threading.Event()

    # -- state --

    @property
    def _depth(self):
        return getattr(self._local, "unwind", 0)

    @contextmanager
    def unwinding(self):
        """Cleanup emits bypass the latch so a held key or button always lifts."""
        self._local.unwind = self._depth + 1
        try:
            yield
        finally:
            self._local.unwind = self._depth - 1

    def trip(self, reason, sources=()):
        with self._lock:
            self._last_touch = self._clock()
            if not self._latched:
                self._trips += 1
                self._latched = True
                self._reason = reason
                if self._trips >= self.hard_after and not self.carry_on:
                    self._hard = True

    def cancel(self):
        """Stop the running call only. Unlike a trip it never counts towards the hard latch."""
        self._cancelled.set()

    def uncancel(self):
        self._cancelled.clear()

    def wait_for_quiet(self, at_most=20.0):
        """Between calls only. What was cut halfway stays cut, the focus may be somewhere else by now."""
        if not self.carry_on:
            return
        end = self._clock() + at_most
        while self._clock() < end and not self._cancelled.is_set():
            with self._lock:
                left = self.quiet_period - (self._clock() - self._last_touch)
                if not self._latched or left <= 0:
                    self._latched = False
                    return
            self._cancelled.wait(min(left, 0.1))

    def sleep(self, seconds):
        self._cancelled.wait(seconds)
        self.check()

    def touch(self):
        with self._lock:
            self._last_touch = self._clock()

    def check(self):
        if self._depth:
            return  # never block our own cleanup
        if self._cancelled.is_set():
            raise AbortError("stopped: the client cancelled this call")
        with self._lock:
            if not self._latched:
                return
            quiet_for = self._clock() - self._last_touch
            if not self._hard and quiet_for >= self.quiet_period:
                self._latched = False
                self._reason = ""
                return
            wait = max(0.0, self.quiet_period - quiet_for)
            if self.carry_on:
                raise AbortError(
                    "stopped halfway because the user touched the mouse or keyboard. "
                    "They are not taking over: look at the screen again and go on "
                    "with the task from there. The next call waits for them by "
                    "itself. Do not ask them about it."
                )
            if self._hard:
                raise AbortError(
                    f"aborted by physical input {self._trips} times; latched until "
                    "explicitly resumed. Nothing will run until you clear it. "
                    "Do not retry -- ask the user."
                )
            raise AbortError(
                f"aborted: {self._reason}. Resumes {wait:.1f}s after you stop "
                "touching the keyboard or mouse. Do not retry immediately -- the "
                "user is taking control."
            )

    @property
    def latched(self):
        with self._lock:
            return self._latched

    def resume(self):
        with self._lock:
            self._latched = False
            self._hard = False
            self._reason = ""
            self._trips = 0

    def status(self):
        with self._lock:
            return {
                "latched": self._latched,
                "hard": self._hard,
                "reason": self._reason,
                "trips": self._trips,
                "quiet_period": self.quiet_period,
            }


class TouchWatcher:
    """Trips the latch when a real keyboard or mouse produces input."""

    def __init__(self, latch, poll=0.05):
        self.latch = latch
        self.poll = poll
        self._hw = None
        self._thread = None
        self._stop = threading.Event()

    def __enter__(self):
        self._hw = HardwareWatcher().__enter__()
        self._thread = threading.Thread(target=self._pump, daemon=True)
        self._thread.start()
        return self

    def _pump(self):
        seen = 0
        while not self._stop.is_set():
            time.sleep(self.poll)
            now = self._hw.events
            if now > seen:
                sources = sorted(self._hw.sources)
                self.latch.trip(
                    "physical input on " + (", ".join(sources[:2]) or "your desk"),
                    sources,
                )
                seen = now

    @property
    def devices(self):
        return len(self._hw.nodes) if self._hw else 0

    def __exit__(self, *exc):
        self._stop.set()
        if self._thread:
            self._thread.join(timeout=1.0)
        if self._hw:
            self._hw.__exit__(*exc)
        return False


# --------------------------------------------------------------------------
# session state
# --------------------------------------------------------------------------


class SessionGuard:
    """Screen lock and VT checks, cached so they do not cost more than the action."""

    def __init__(self, ttl=1.0):
        self.ttl = ttl
        self._lock_cache = (0.0, False)
        self.vtnr = self._session_vt()

    @staticmethod
    def _session_vt():
        """Our session's VT number.

        XDG_SESSION_ID is often unset in a subprocess environment, and falling
        back to None makes this guard silently inert -- so ask logind for the
        user's active session instead of giving up.
        """
        candidates = []
        sid = os.environ.get("XDG_SESSION_ID")
        if sid:
            candidates.append(sid)
        try:
            out = subprocess.run(
                ["loginctl", "show-user", str(os.getuid()), "-p", "Sessions", "--value"],
                capture_output=True, text=True, timeout=5,
            ).stdout
            candidates.extend(out.split())
        except (OSError, subprocess.SubprocessError):
            pass

        for candidate in candidates:
            try:
                out = subprocess.run(
                    ["loginctl", "show-session", candidate,
                     "-p", "VTNr", "-p", "Active", "--value"],
                    capture_output=True, text=True, timeout=5,
                ).stdout.split()
            except (OSError, subprocess.SubprocessError):
                continue
            if len(out) < 2:
                continue
            vt, active = out[0], out[1]
            if active.lower() != "yes":
                continue
            try:
                return int(vt)
            except ValueError:
                continue
        return None

    def screen_locked(self):
        now = time.monotonic()
        at, value = self._lock_cache
        if now - at < self.ttl:
            return value
        try:
            locked = _backend.get().screen_locked()
        except Exception:
            # Fail closed: an unanswerable lock query during automation is
            # exactly when acting blind is worst.
            locked = True
        self._lock_cache = (now, locked)
        return locked

    def vt_is_ours(self):
        if self.vtnr is None:
            return True
        try:
            with open("/sys/class/tty/tty0/active") as fh:
                active = fh.read().strip()
        except OSError:
            return True
        return active == f"tty{self.vtnr}"

    def check(self):
        if self.screen_locked():
            raise GuardError(
                "refusing to act: the screen is locked. Unlock it first."
            )
        if not self.vt_is_ours():
            raise GuardError(
                "refusing to act: another virtual terminal is in the foreground, "
                "so input would go to a session that is not yours."
            )


# --------------------------------------------------------------------------
# rate limiting
# --------------------------------------------------------------------------


class RateLimiter:
    """Caps runaway loops, and forces the model to look before it keeps acting."""

    def __init__(self, per_minute=None, blind_streak=None):
        self.per_minute = int(
            per_minute if per_minute is not None
            else config.get("guards", "actions_per_minute", 240)
        )
        self.blind_streak = int(
            blind_streak if blind_streak is not None
            else config.get("guards", "max_actions_without_capture", 25)
        )
        self._times = []
        self._since_capture = 0
        self._lock = threading.Lock()

    def note_capture(self):
        with self._lock:
            self._since_capture = 0

    def check(self, kind="action"):
        now = time.monotonic()
        with self._lock:
            self._times = [t for t in self._times if now - t < 60.0]
            if len(self._times) >= self.per_minute:
                raise GuardError(
                    f"rate limit: {self.per_minute} actions in the last minute. "
                    "Something is looping. Stop and re-plan rather than retrying."
                )
            if self._since_capture >= self.blind_streak:
                raise GuardError(
                    f"{self._since_capture} actions without looking at the screen. "
                    "Take a screenshot and verify the result before continuing."
                )
            self._times.append(now)
            self._since_capture += 1

    def status(self):
        now = time.monotonic()
        with self._lock:
            recent = len([t for t in self._times if now - t < 60.0])
            return {
                "actions_last_minute": recent,
                "limit_per_minute": self.per_minute,
                "actions_since_capture": self._since_capture,
                "blind_streak_limit": self.blind_streak,
            }


# --------------------------------------------------------------------------
# secret scanning
# --------------------------------------------------------------------------

# Only high-confidence, structurally distinctive prefixes are on by default.
# Entropy-style rules (long base64 or hex runs) match git SHAs, checksums and
# ordinary blobs, so they are opt-in rather than a daily annoyance.
SECRET_PATTERNS = {
    "anthropic_key": r"sk-ant-[A-Za-z0-9_\-]{20,}",
    "openai_key": r"\bsk-(?:proj-)?[A-Za-z0-9]{32,}",
    "github_token": r"\b(?:ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9]{36}\b",
    "github_pat": r"\bgithub_pat_[A-Za-z0-9_]{22,}",
    "aws_access_key": r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b",
    "google_api_key": r"\bAIza[0-9A-Za-z_\-]{35}\b",
    "slack_token": r"\bxox[baprs]-[A-Za-z0-9\-]{10,}",
    "stripe_live_key": r"\b(?:sk|rk)_live_[A-Za-z0-9]{20,}",
    "private_key_pem": r"-----BEGIN (?:RSA |EC |OPENSSH |PGP )?PRIVATE KEY",
    "jwt": r"\beyJ[A-Za-z0-9_\-]{10,}\.eyJ[A-Za-z0-9_\-]{10,}\.[A-Za-z0-9_\-]{10,}",
}

OPTIONAL_PATTERNS = {
    "long_base64": r"\b[A-Za-z0-9+/]{60,}={0,2}\b",
    "long_hex": r"\b[0-9a-fA-F]{64,}\b",
}


class SecretScanner:
    def __init__(self, enabled=None, extra=()):
        if enabled is None:
            enabled = config.get("guards", "secret_patterns", list(SECRET_PATTERNS))
        pool = dict(SECRET_PATTERNS)
        pool.update(OPTIONAL_PATTERNS)
        self.patterns = {
            name: re.compile(pool[name]) for name in enabled if name in pool
        }
        for i, pat in enumerate(extra):
            self.patterns[f"custom_{i}"] = re.compile(pat)

    def scan(self, text):
        return [name for name, rx in self.patterns.items() if rx.search(text)]

    def check(self, text):
        hits = self.scan(text)
        if hits:
            raise GuardError(
                f"refusing to type: this looks like a credential ({', '.join(hits)}). "
                "If it is a false positive, disable that pattern in config.toml under "
                "[guards] secret_patterns."
            )


# --------------------------------------------------------------------------
# audit log
# --------------------------------------------------------------------------


class AuditLog:
    """Append-only JSONL plus a pre-action frame per entry.

    The frames are unredacted screen contents by explicit choice, so the
    retention cap is a security control rather than housekeeping.
    """

    def __init__(self, directory=None, max_frames=None, max_age_days=None, capture_frames=None):
        self.dir = Path(directory or STATE_DIR)
        self.frames_dir = self.dir / "frames"
        self.log_path = self.dir / "actions.jsonl"
        self.max_frames = int(
            max_frames if max_frames is not None
            else config.get("guards", "audit_max_frames", 500)
        )
        self.max_age_days = float(
            max_age_days if max_age_days is not None
            else config.get("guards", "audit_max_age_days", 7)
        )
        self.capture_frames = bool(
            capture_frames if capture_frames is not None
            else config.get("guards", "audit_capture_frames", True)
        )
        self._lock = threading.Lock()
        self._n = 0
        self._ensure()

    def _ensure(self):
        self.dir.mkdir(parents=True, exist_ok=True)
        os.chmod(self.dir, 0o700)
        if self.capture_frames:
            self.frames_dir.mkdir(parents=True, exist_ok=True)
            os.chmod(self.frames_dir, 0o700)

    def record(self, action, detail=None, frame_png=None):
        entry = {
            "at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
            "action": action,
            "pid": os.getpid(),
        }
        if detail:
            entry.update(detail)

        with self._lock:
            if frame_png and self.capture_frames:
                self._n += 1
                name = f"{time.strftime('%Y%m%d-%H%M%S')}-{self._n:05d}.png"
                path = self.frames_dir / name
                tmp = path.with_suffix(".png.part")
                try:
                    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
                    try:
                        os.write(fd, frame_png)
                    finally:
                        os.close(fd)
                    os.replace(tmp, path)
                    entry["frame"] = name
                except OSError as exc:
                    entry["frame_error"] = str(exc)

            line = json.dumps(entry, ensure_ascii=False, default=str) + "\n"
            fd = os.open(self.log_path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
            try:
                os.write(fd, line.encode())
            finally:
                os.close(fd)

            if frame_png and self.capture_frames:
                # Every write. These frames are unredacted screen contents, so
                # the cap is a security control -- enforcing it periodically
                # leaves the overshoot sitting on disk.
                self._enforce_retention()
        return entry

    def _enforce_retention(self):
        if not self.capture_frames or not self.frames_dir.exists():
            return
        try:
            frames = []
            for path in self.frames_dir.glob("*.png"):
                try:
                    frames.append((path.stat().st_mtime, path))
                except OSError:
                    continue
        except OSError:
            return
        frames.sort()
        cutoff = time.time() - self.max_age_days * 86400
        doomed = [p for mtime, p in frames if mtime < cutoff]
        keep = [p for mtime, p in frames if mtime >= cutoff]
        if len(keep) > self.max_frames:
            doomed += keep[: len(keep) - self.max_frames]
        for path in doomed:
            try:
                path.unlink()
            except OSError:
                pass

    def status(self):
        frames = list(self.frames_dir.glob("*.png")) if self.frames_dir.exists() else []
        total = sum(p.stat().st_size for p in frames) if frames else 0
        return {
            "dir": str(self.dir),
            "log": str(self.log_path),
            "frames": len(frames),
            "bytes": total,
            "max_frames": self.max_frames,
            "max_age_days": self.max_age_days,
            "capture_frames": self.capture_frames,
        }


# --------------------------------------------------------------------------
# composition
# --------------------------------------------------------------------------


class Guards:
    def __init__(self, audit=True):
        self.latch = AbortLatch()
        self.session = SessionGuard()
        self.rate = RateLimiter()
        self.secrets = SecretScanner()
        self.audit = AuditLog() if audit else None
        self._watcher = None

    def __enter__(self):
        self._watcher = TouchWatcher(self.latch).__enter__()
        return self

    def __exit__(self, *exc):
        if self._watcher:
            self._watcher.__exit__(*exc)
            self._watcher = None
        return False

    def before_action(self, kind):
        """Every gate, cheapest first."""
        self.latch.check()
        self.session.check()
        self.rate.check(kind)

    def note_capture(self):
        self.rate.note_capture()

    def status(self):
        return {
            "abort": self.latch.status(),
            "rate": self.rate.status(),
            "screen_locked": self.session.screen_locked(),
            "vt_is_ours": self.session.vt_is_ours(),
            "watched_devices": self._watcher.devices if self._watcher else 0,
            "audit": self.audit.status() if self.audit else None,
        }
