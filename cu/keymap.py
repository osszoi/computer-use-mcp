"""Compile the user's live XKB keymap and derive char -> keystroke.

With uinput we emit scancodes, and X applies the layout to decide what
character appears. So "type this string" becomes our problem, unlike xdotool
which remapped keysyms for us.

Hardcoding a US table would be wrong the moment the layout changes, and it is
the bug behind ydotool's "keyboard layout setting ignored". Instead: read the
rule names off the running X server and compile the real keymap through
libxkbcommon, which returns the required modifiers *per level* rather than
leaving us to infer shift from column position.
"""

import ctypes
import subprocess

# X keycode = evdev code + 8. Verified empirically: injecting evdev 42
# (KEY_LEFTSHIFT) and querying X reports keycode 50.
XKB_KEYCODE_OFFSET = 8

# Which evdev key produces each XKB modifier. Resolved from the keymap rather
# than hardcoded, because `compose:ralt` binds Right Alt to Multi_key and NOT to
# ISO_Level3_Shift -- a naive port looks up ISO_Level3_Shift, gets 0, and
# silently emits keycode 0 for every Level-3 chord.
MOD_KEYSYMS = {
    "Shift": ("Shift_L", "Shift_R"),
    "Control": ("Control_L", "Control_R"),
    "Mod1": ("Alt_L", "Meta_L"),
    "Mod2": ("Num_Lock",),
    "Mod3": ("ISO_Level5_Shift",),
    "Mod4": ("Super_L", "Super_R"),
    "Mod5": ("ISO_Level3_Shift", "Mode_switch"),
}

# Never emit KEY_RIGHTALT for "Alt": with compose:ralt it starts a compose
# sequence and swallows the next two keystrokes.
ALT_EVDEV = 56  # KEY_LEFTALT

# XKB defines these as modifier placeholders, not physical keys. They still sit
# in the keycode range and still report keysyms, so subtracting 8 yields an
# evdev code that no real key produces -- pressing it does nothing while the
# table claims it works. Real keys carry physical position names (AE01, LFSH).
VIRTUAL_KEY_NAMES = {"LVL3", "LVL5", "ALT", "META", "SUPR", "HYPR", "MDSW"}

# Names a model is likely to use that X does not actually define.
KEYSYM_ALIASES = {
    "enter": "Return",
    "esc": "Escape",
    "pagedown": "Next",
    "pgdn": "Next",
    "pageup": "Prior",
    "pgup": "Prior",
    "del": "Delete",
    "ins": "Insert",
    "capslock": "Caps_Lock",
    "win": "Super_L",
    "cmd": "Super_L",
    "super": "Super_L",
    "meta": "Super_L",
    "ctrl": "Control_L",
    "control": "Control_L",
    "alt": "Alt_L",
    "shift": "Shift_L",
    "spacebar": "space",
}


class KeymapError(RuntimeError):
    pass


class _RuleNames(ctypes.Structure):
    _fields_ = [
        ("rules", ctypes.c_char_p),
        ("model", ctypes.c_char_p),
        ("layout", ctypes.c_char_p),
        ("variant", ctypes.c_char_p),
        ("options", ctypes.c_char_p),
    ]


def live_rule_names():
    """_XKB_RULES_NAMES off the root window: rules, model, layout, variant, options."""
    try:
        out = subprocess.run(
            ["xprop", "-root", "_XKB_RULES_NAMES"],
            capture_output=True, text=True, timeout=5,
        ).stdout
    except (OSError, subprocess.SubprocessError):
        return None
    if "=" not in out:
        return None
    import re

    parts = re.findall(r'"([^"]*)"', out.split("=", 1)[1])
    if len(parts) < 5:
        parts += [""] * (5 - len(parts))
    return tuple(parts[:5])


class Keymap:
    def __init__(self, rule_names=None):
        self.rule_names = rule_names or live_rule_names()
        if not self.rule_names:
            raise KeymapError("could not read _XKB_RULES_NAMES from the X root window")

        try:
            self.lib = ctypes.CDLL("libxkbcommon.so.0")
        except OSError as exc:
            raise KeymapError(f"cannot load libxkbcommon.so.0: {exc}") from exc
        self._bind()

        self.ctx = self.lib.xkb_context_new(0)
        if not self.ctx:
            raise KeymapError("xkb_context_new failed")

        rules, model, layout, variant, options = self.rule_names
        names = _RuleNames(
            rules.encode() or None,
            model.encode() or None,
            layout.encode() or None,
            variant.encode() or None,
            options.encode() or None,
        )
        self.keymap = self.lib.xkb_keymap_new_from_names(self.ctx, ctypes.byref(names), 0)
        if not self.keymap:
            raise KeymapError(f"could not compile keymap for {self.rule_names}")

        self.num_layouts = self.lib.xkb_keymap_num_layouts(self.keymap)
        self.mod_names = self._mod_names()
        self.char_to_key = {}
        self.keysym_to_key = {}
        self.modifier_keys = {}
        self._build()

    def _bind(self):
        L = self.lib
        L.xkb_context_new.argtypes = [ctypes.c_int]
        L.xkb_context_new.restype = ctypes.c_void_p
        L.xkb_context_unref.argtypes = [ctypes.c_void_p]
        L.xkb_keymap_new_from_names.argtypes = [
            ctypes.c_void_p, ctypes.POINTER(_RuleNames), ctypes.c_int]
        L.xkb_keymap_new_from_names.restype = ctypes.c_void_p
        L.xkb_keymap_unref.argtypes = [ctypes.c_void_p]
        L.xkb_keymap_min_keycode.argtypes = [ctypes.c_void_p]
        L.xkb_keymap_min_keycode.restype = ctypes.c_uint32
        L.xkb_keymap_max_keycode.argtypes = [ctypes.c_void_p]
        L.xkb_keymap_max_keycode.restype = ctypes.c_uint32
        L.xkb_keymap_num_layouts.argtypes = [ctypes.c_void_p]
        L.xkb_keymap_num_layouts.restype = ctypes.c_uint32
        L.xkb_keymap_num_levels_for_key.argtypes = [
            ctypes.c_void_p, ctypes.c_uint32, ctypes.c_uint32]
        L.xkb_keymap_num_levels_for_key.restype = ctypes.c_uint32
        L.xkb_keymap_key_get_syms_by_level.argtypes = [
            ctypes.c_void_p, ctypes.c_uint32, ctypes.c_uint32, ctypes.c_uint32,
            ctypes.POINTER(ctypes.POINTER(ctypes.c_uint32))]
        L.xkb_keymap_key_get_syms_by_level.restype = ctypes.c_int
        L.xkb_keymap_key_get_mods_for_level.argtypes = [
            ctypes.c_void_p, ctypes.c_uint32, ctypes.c_uint32, ctypes.c_uint32,
            ctypes.POINTER(ctypes.c_uint32), ctypes.c_size_t]
        L.xkb_keymap_key_get_mods_for_level.restype = ctypes.c_size_t
        L.xkb_keymap_num_mods.argtypes = [ctypes.c_void_p]
        L.xkb_keymap_num_mods.restype = ctypes.c_uint32
        L.xkb_keymap_mod_get_name.argtypes = [ctypes.c_void_p, ctypes.c_uint32]
        L.xkb_keymap_mod_get_name.restype = ctypes.c_char_p
        L.xkb_keysym_to_utf32.argtypes = [ctypes.c_uint32]
        L.xkb_keysym_to_utf32.restype = ctypes.c_uint32
        L.xkb_keysym_get_name.argtypes = [ctypes.c_uint32, ctypes.c_char_p, ctypes.c_size_t]
        L.xkb_keysym_get_name.restype = ctypes.c_int
        L.xkb_keysym_from_name.argtypes = [ctypes.c_char_p, ctypes.c_int]
        L.xkb_keysym_from_name.restype = ctypes.c_uint32
        L.xkb_keymap_key_get_name.argtypes = [ctypes.c_void_p, ctypes.c_uint32]
        L.xkb_keymap_key_get_name.restype = ctypes.c_char_p

    def _mod_names(self):
        return [
            self.lib.xkb_keymap_mod_get_name(self.keymap, i).decode()
            for i in range(self.lib.xkb_keymap_num_mods(self.keymap))
        ]

    def keysym_name(self, sym):
        buf = ctypes.create_string_buffer(64)
        n = self.lib.xkb_keysym_get_name(sym, buf, 64)
        return buf.value.decode() if n > 0 else None

    def _syms_at(self, keycode, layout, level):
        arr = ctypes.POINTER(ctypes.c_uint32)()
        n = self.lib.xkb_keymap_key_get_syms_by_level(
            self.keymap, keycode, layout, level, ctypes.byref(arr))
        return [arr[i] for i in range(n)] if n > 0 else []

    def _mods_at(self, keycode, layout, level, want=4):
        masks = (ctypes.c_uint32 * want)()
        n = self.lib.xkb_keymap_key_get_mods_for_level(
            self.keymap, keycode, layout, level, masks, want)
        return [masks[i] for i in range(n)]

    def key_name(self, keycode):
        raw = self.lib.xkb_keymap_key_get_name(self.keymap, keycode)
        return raw.decode() if raw else None

    def _real_keys(self):
        """Keycodes backed by a physical key, with their evdev codes."""
        lo = self.lib.xkb_keymap_min_keycode(self.keymap)
        hi = self.lib.xkb_keymap_max_keycode(self.keymap)
        for kc in range(lo, hi + 1):
            evdev = kc - XKB_KEYCODE_OFFSET
            if evdev < 1 or evdev > 247:
                continue
            if (self.key_name(kc) or "") in VIRTUAL_KEY_NAMES:
                continue
            yield kc, evdev

    def _build(self):
        # pass 1: which evdev key produces each modifier
        sym_to_evdev = {}
        for kc, evdev in self._real_keys():
            for sym in self._syms_at(kc, 0, 0):
                name = self.keysym_name(sym)
                if name and name not in sym_to_evdev:
                    sym_to_evdev[name] = evdev

        for mod, candidates in MOD_KEYSYMS.items():
            for cand in candidates:
                if cand in sym_to_evdev:
                    self.modifier_keys[mod] = sym_to_evdev[cand]
                    break

        # pass 2: char and keysym tables, keyed by keysym VALUE so that every
        # alias (Page_Down/Next, Page_Up/Prior) resolves to the same entry
        for kc, evdev in self._real_keys():
            for level in range(self.lib.xkb_keymap_num_levels_for_key(self.keymap, kc, 0)):
                masks = self._mods_at(kc, 0, level)
                mods = self._mask_to_keys(masks[0]) if masks else frozenset()
                if mods is None:
                    continue  # needs a modifier this keymap cannot actually press
                for sym in self._syms_at(kc, 0, level):
                    if sym and sym not in self.keysym_to_key:
                        self.keysym_to_key[sym] = (evdev, mods)
                    cp = self.lib.xkb_keysym_to_utf32(sym)
                    if cp:
                        ch = chr(cp)
                        if ch not in self.char_to_key:
                            self.char_to_key[ch] = (evdev, mods)

    def _mask_to_keys(self, mask):
        keys = set()
        for idx, name in enumerate(self.mod_names):
            if not (mask & (1 << idx)):
                continue
            if name in ("Lock", "Mod2"):
                continue  # CapsLock / NumLock are states, not things to hold
            key = self.modifier_keys.get(name)
            if key is None:
                return None
            keys.add(key)
        return frozenset(keys)

    # --- lookups ---

    def for_char(self, ch):
        return self.char_to_key.get(ch)

    def keysym_from_name(self, name):
        """Resolve a name to a keysym value, tolerating aliases and case."""
        candidates = [name]
        alias = KEYSYM_ALIASES.get(name.lower())
        if alias:
            candidates.insert(0, alias)
        for cand in candidates:
            sym = self.lib.xkb_keysym_from_name(cand.encode(), 0)
            if sym:
                return sym
            sym = self.lib.xkb_keysym_from_name(cand.encode(), 1)  # case-insensitive
            if sym:
                return sym
        if len(name) == 1:
            return self.lib.xkb_keysym_from_name(name.encode(), 0)
        return 0

    def for_keysym(self, name):
        sym = self.keysym_from_name(name)
        return self.keysym_to_key.get(sym) if sym else None

    def missing_modifiers(self):
        """Modifiers referenced by the keymap that we cannot actually press."""
        referenced = set()
        for _, mods in self.char_to_key.values():
            referenced |= mods
        return {
            name for name in ("Shift", "Control", "Mod1", "Mod4")
            if name not in self.modifier_keys
        }

    def groups_are_identical(self):
        """True when every extra layout group produces the same symbols as group 0.

        `us,us` configures two groups that cannot differ, so a group switch is
        harmless. Refusing merely because more than one group exists would brick
        typing on a completely normal desktop.
        """
        if self.num_layouts <= 1:
            return True
        lo = self.lib.xkb_keymap_min_keycode(self.keymap)
        hi = self.lib.xkb_keymap_max_keycode(self.keymap)
        for kc in range(lo, hi + 1):
            base = self.lib.xkb_keymap_num_levels_for_key(self.keymap, kc, 0)
            for group in range(1, self.num_layouts):
                if self.lib.xkb_keymap_num_levels_for_key(self.keymap, kc, group) != base:
                    return False
                for level in range(base):
                    if self._syms_at(kc, 0, level) != self._syms_at(kc, group, level):
                        return False
        return True

    def close(self):
        if getattr(self, "keymap", None):
            self.lib.xkb_keymap_unref(self.keymap)
            self.keymap = None
        if getattr(self, "ctx", None):
            self.lib.xkb_context_unref(self.ctx)
            self.ctx = None

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()
        return False
