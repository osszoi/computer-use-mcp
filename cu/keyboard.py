"""Typing: text, chords, and the Unicode escape hatch.

Three hazards this layer exists to handle.

**Your hands.** If a real modifier is physically held while we type, the output
is corrupted and we *cannot* fix it: the kernel drops a release for a key our
device never pressed, so emitting an explicit Shift-up does nothing. Detection
is the only answer, so every burst is preceded by an EVIOCGKEY sweep of the real
keyboards.

**Layout drift.** Scancodes are positional. The tables come from the live XKB
keymap, and are refused if a second, *differing* layout group is configured.

**Unicode.** Raw scancodes cannot express characters the layout does not carry.
What happens then is the backend's business: X lends a spare keycode for one
tap; Wayland has no such thing, so the run goes through the clipboard and a
real ctrl+v.
"""

import fcntl
import os
import random
import re
import time
from contextlib import contextmanager

from . import _uapi as u
from . import backend as _backend
from . import config
from .backend import BackendError
from .keymap import Keymap, KeymapError
from .watch import real_input_nodes

# _IOC(_IOC_READ, 'E', 0x18, 96), confirmed against linux/input.h by the compiler
EVIOCGKEY_96 = 0x80604518
KEY_BITMAP_BYTES = 96

REAL_MODIFIERS = {
    29: "Ctrl", 97: "Ctrl",
    42: "Shift", 54: "Shift",
    56: "Alt", 100: "AltGr",
    125: "Super", 126: "Super",
}

CHORD_MODIFIERS = {
    "ctrl": "Control", "control": "Control",
    "shift": "Shift",
    "alt": "Mod1", "meta": "Mod1",
    "super": "Mod4", "win": "Mod4", "cmd": "Mod4",
}

# Hold a key longer than this and X autorepeat starts producing extra characters.
MAX_HOLD = 0.5

# The typing-test convention: one "word" is five characters, spaces included.
# Lets a score from an online test be used here directly.
CHARS_PER_WORD = 5

# One character per write, evenly paced. Batching many keystrokes into a single
# os.write delivers them to X in one instant and xterm drops them -- measured:
# 64-char batches lost 22 of 95 characters, 8-char batches lost 8, while
# one-per-write was byte-exact at every delay tried. Average rate was not the
# variable; burstiness was. This floor keeps us on the safe side of that.
MIN_INTERVAL = 0.001
MAX_WPM = 60.0 / (MIN_INTERVAL * CHARS_PER_WORD)


def default_wpm():
    return float(config.get("typing", "wpm", 65.0))


def default_jitter():
    return float(config.get("typing", "jitter", 0.0))


def test_wpm():
    """Speed for this project's own suites -- correctness, not realism."""
    return float(config.get("typing", "test_wpm", 500.0))


def wpm_to_interval(wpm):
    """Words per minute -> seconds between characters."""
    if wpm is None:
        wpm = default_wpm()
    wpm = float(wpm)
    if wpm <= 0:
        raise KeyboardError(f"wpm must be positive, got {wpm}")
    return max(MIN_INTERVAL, 60.0 / (wpm * CHARS_PER_WORD))


def interval_to_wpm(interval):
    return 60.0 / (max(interval, MIN_INTERVAL) * CHARS_PER_WORD)

# A modifier must reach X before the button event it is meant to qualify,
# or the app sees a plain click.
MODIFIER_SETTLE = 0.02


class KeyboardError(RuntimeError):
    pass


def split_combo(combo):
    """'ctrl+shift+t' -> ['ctrl','shift','t'], and 'ctrl++' -> ['ctrl','+']."""
    if len(combo) == 1:
        return [combo]
    parts = combo.split("+")
    out = []
    for i, part in enumerate(parts):
        if part:
            out.append(part)
        elif i == len(parts) - 1 and out:
            out.append("+")  # the trailing empty field *is* the plus key
    return out


def held_physical_modifiers():
    """Modifiers currently down on real keyboards, via EVIOCGKEY."""
    held = {}
    for path, name in real_input_nodes():
        try:
            fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK)
        except OSError:
            continue
        try:
            buf = bytearray(KEY_BITMAP_BYTES)
            fcntl.ioctl(fd, EVIOCGKEY_96, buf)
            for code, label in REAL_MODIFIERS.items():
                if buf[code // 8] & (1 << (code % 8)):
                    held.setdefault(label, []).append(name)
        except OSError:
            pass
        finally:
            os.close(fd)
    return held


class Keyboard:
    def __init__(self, session, keymap=None, strict_layout=True, wpm=None):
        self.session = session
        self.backend = _backend.get()
        self.km = keymap or Keymap()
        self.strict_layout = strict_layout
        self.wpm = float(wpm) if wpm is not None else default_wpm()
        self._verify_layout()

    @property
    def interval(self):
        return wpm_to_interval(self.wpm)

    def _verify_layout(self):
        missing = self.km.missing_modifiers()
        if missing:
            raise KeymapError(
                f"these modifiers did not resolve to a real key: {sorted(missing)}. "
                "Chords using them would silently emit keycode 0."
            )
        if self.strict_layout and self.km.num_layouts > 1:
            # Refusing merely because several groups exist would brick typing on
            # a normal desktop; `us,us` cannot change a single character.
            if not self.km.groups_are_identical():
                raise KeymapError(
                    f"{self.km.num_layouts} differing layout groups are configured "
                    f"({self.km.rule_names[2]}). There is no reliable way to read the "
                    "active group here, so typed characters could be wrong."
                )

    # --- guards ---

    def preflight(self):
        held = held_physical_modifiers()
        if held:
            detail = "; ".join(
                f"{mod} (on {', '.join(sorted(set(devs)))})" for mod, devs in held.items()
            )
            raise KeyboardError(
                f"refusing to type: you are physically holding {detail}. "
                "The kernel drops a release for a key this device never pressed, "
                "so the modifier cannot be cleared from here -- the text would "
                "come out corrupted."
            )

    # --- emitting ---

    def _press_batches(self, evdev, mods):
        mods = sorted(mods)
        batches = []
        for m in mods:
            batches.append([(u.EV_KEY, m, 1)])
        batches.append([(u.EV_KEY, evdev, 1)])
        batches.append([(u.EV_KEY, evdev, 0)])
        for m in reversed(mods):
            batches.append([(u.EV_KEY, m, 0)])
        return batches

    def type_text(self, text, wpm=None, gate=True, jitter=None):
        """Type a string at a given words-per-minute.

        `wpm` uses the typing-test definition (5 characters per word), so a
        score from an online test can be passed straight in. Pacing is
        deadline-based rather than sleep-per-character so the emit time does not
        accumulate into drift and the achieved rate matches the requested one.
        """
        if not text:
            return {"typed": 0, "direct": 0, "unicode": 0, "wpm": wpm or self.wpm}
        self.preflight()
        if gate:
            self.session._gate_focus()

        interval = wpm_to_interval(self.wpm if wpm is None else wpm)
        jitter = default_jitter() if jitter is None else jitter
        direct = unicode_n = 0
        dev = self.session.keyboard

        started = time.perf_counter()
        next_at = started
        i = 0
        while i < len(text):
            entry = self._entry_for(text[i])
            if entry:
                dev.emit_batches(self._press_batches(*entry))
                direct += 1
                n = 1
            else:
                # Hand the whole foreign run over at once: the fallback costs
                # more than any interval, and a paste wants the run intact.
                j = i + 1
                while j < len(text) and not self._entry_for(text[j]):
                    j += 1
                self._type_foreign(text[i:j])
                n = j - i
                unicode_n += n
            i += n
            step = interval * n
            if jitter:
                step *= 1.0 + random.uniform(-jitter, jitter)
            next_at += step
            remaining = next_at - time.perf_counter()
            if remaining > 0:
                time.sleep(remaining)
            elif remaining < -interval:
                next_at = time.perf_counter()  # fell behind; do not bank the debt

        elapsed = time.perf_counter() - started
        return {
            "typed": direct + unicode_n,
            "direct": direct,
            "unicode": unicode_n,
            "wpm": round(len(text) / CHARS_PER_WORD / (elapsed / 60.0), 1) if elapsed else None,
            "seconds": round(elapsed, 3),
        }

    def _entry_for(self, ch):
        """A newline in typed text means Return, as in `xdotool type`.

        Left to the keymap it resolves to KEY_LINEFEED (evdev 101), a key no
        physical keyboard has, so the character silently did nothing.
        """
        if ch == "\n":
            return self.km.for_keysym("Return")
        return self.km.for_char(ch)

    def _type_foreign(self, run):
        try:
            self.backend.type_foreign(self, run)
        except BackendError as exc:
            raise KeyboardError(str(exc)) from exc

    def key(self, combo, repeat=1, gate=True):
        """A chord such as 'ctrl+s', 'ctrl+shift+t', 'Return', 'Page_Down'."""
        self.preflight()
        if gate:
            self.session._gate_focus()

        parts = split_combo(combo)
        if not parts:
            raise KeyboardError(f"empty key combo: {combo!r}")

        mods = set()
        base = parts[-1]
        for part in parts[:-1]:
            mod = CHORD_MODIFIERS.get(part.lower())
            if mod is None:
                raise KeyboardError(
                    f"{part!r} is not a modifier. Use ctrl, shift, alt or super."
                )
            key = self.km.modifier_keys.get(mod)
            if key is None:
                raise KeyboardError(
                    f"{part!r} does not map to a real key on this layout"
                )
            mods.add(key)

        if base is None:
            raise KeyboardError(f"no non-modifier key in {combo!r}")

        entry = self.km.for_keysym(base)
        if entry is None and len(base) == 1:
            entry = self.km.for_char(base)
        if entry is None:
            raise KeyboardError(
                f"unknown key {base!r}. Use an X keysym name such as Return, Tab, "
                "Escape, Page_Down, F5, or a single character."
            )
        evdev, base_mods = entry
        all_mods = mods | set(base_mods)

        batches = []
        for _ in range(max(1, repeat)):
            batches.extend(self._press_batches(evdev, all_mods))
        self.session.keyboard.emit_batches(batches)
        return {"combo": combo, "evdev": evdev, "modifiers": sorted(all_mods),
                "repeat": repeat}

    def resolve_modifiers(self, modifiers):
        """'ctrl+shift' or ['ctrl','shift'] -> the evdev codes to hold."""
        if not modifiers:
            return []
        if isinstance(modifiers, str):
            names = [p for p in re.split(r"[+\s,]+", modifiers) if p]
        else:
            names = list(modifiers)
        codes = []
        for name in names:
            mod = CHORD_MODIFIERS.get(name.lower())
            if mod is None:
                raise KeyboardError(
                    f"{name!r} is not a modifier. Use ctrl, shift, alt or super."
                )
            code = self.km.modifier_keys.get(mod)
            if code is None:
                raise KeyboardError(
                    f"{name!r} does not map to a real key on this layout"
                )
            if code not in codes:
                codes.append(code)
        return codes

    @contextmanager
    def holding(self, modifiers, gate=True):
        """Hold modifiers around another action, e.g. ctrl+click or shift+scroll.

        The modifier lives on the keyboard device while the pointer acts, which
        is what a hand does. Release goes through the abort latch's unwinding
        path so a mid-action abort cannot strand ctrl in the down state -- that
        would silently change the meaning of everything the user typed next.
        """
        codes = self.resolve_modifiers(modifiers)
        if not codes:
            yield []
            return
        if gate:
            self.preflight()
        dev = self.session.keyboard
        dev.emit_batches([[(u.EV_KEY, c, 1)] for c in codes])
        dev.held.update(codes)
        try:
            # Let X see the modifier before the button event arrives.
            time.sleep(MODIFIER_SETTLE)
            yield codes
        finally:
            with self.session._unwinding():
                dev.emit_batches([[(u.EV_KEY, c, 0)] for c in reversed(codes)])
            dev.held.difference_update(codes)

    def hold(self, name, duration):
        if duration > MAX_HOLD:
            raise KeyboardError(
                f"refusing to hold {name!r} for {duration}s; above ~{MAX_HOLD}s X "
                "autorepeat turns one keypress into a stream of characters"
            )
        entry = self.km.for_keysym(name)
        if entry is None:
            raise KeyboardError(f"unknown key {name!r}")
        evdev, mods = entry
        self.preflight()
        self.session._gate_focus()
        dev = self.session.keyboard
        try:
            dev.emit_batches([[(u.EV_KEY, m, 1)] for m in sorted(mods)]
                             + [[(u.EV_KEY, evdev, 1)]])
            dev.held.add(evdev)
            time.sleep(duration)
        finally:
            dev.emit_batches([[(u.EV_KEY, evdev, 0)]]
                             + [[(u.EV_KEY, m, 0)] for m in sorted(mods, reverse=True)])
            dev.held.discard(evdev)
        return {"key": name, "duration": duration}

    def close(self):
        self.km.close()
