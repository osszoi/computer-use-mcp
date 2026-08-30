"""Keyboard translation logic.

The byte-exact round trip lives in cu/keytest.py, which types into a real
terminal. These cover parsing and the keymap invariants; the Keymap tests need
an X server and skip without one.
"""

import unittest

from cu.keyboard import CHORD_MODIFIERS, split_combo
from cu.keymap import KEYSYM_ALIASES, VIRTUAL_KEY_NAMES, Keymap, KeymapError


class TestSplitCombo(unittest.TestCase):
    def test_simple_chord(self):
        self.assertEqual(split_combo("ctrl+s"), ["ctrl", "s"])
        self.assertEqual(split_combo("ctrl+shift+t"), ["ctrl", "shift", "t"])

    def test_bare_key(self):
        self.assertEqual(split_combo("Return"), ["Return"])
        self.assertEqual(split_combo("a"), ["a"])

    def test_the_plus_key_itself(self):
        self.assertEqual(split_combo("+"), ["+"])
        self.assertEqual(split_combo("ctrl++"), ["ctrl", "+"])

    def test_hyphen_is_not_a_separator(self):
        # '-' is a real key; splitting on it would make ctrl+- unusable.
        self.assertEqual(split_combo("-"), ["-"])
        self.assertEqual(split_combo("ctrl+-"), ["ctrl", "-"])

    def test_modifier_names_recognised(self):
        for name in ("ctrl", "control", "shift", "alt", "super", "win", "cmd"):
            with self.subTest(name=name):
                self.assertIn(name, CHORD_MODIFIERS)


class TestAliasTable(unittest.TestCase):
    def test_names_a_model_would_type_are_covered(self):
        for name in ("enter", "esc", "pagedown", "pageup", "del"):
            self.assertIn(name, KEYSYM_ALIASES)

    def test_aliases_point_at_real_x_keysym_names(self):
        # X defines Next/Prior, not Page_Down/Page_Up, and neither Esc nor Enter.
        self.assertEqual(KEYSYM_ALIASES["pagedown"], "Next")
        self.assertEqual(KEYSYM_ALIASES["pageup"], "Prior")
        self.assertEqual(KEYSYM_ALIASES["esc"], "Escape")
        self.assertEqual(KEYSYM_ALIASES["enter"], "Return")


def _keymap_or_skip():
    try:
        return Keymap()
    except (KeymapError, OSError) as exc:
        raise unittest.SkipTest(f"no usable X keymap here: {exc}")


class TestLiveKeymap(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.km = _keymap_or_skip()

    @classmethod
    def tearDownClass(cls):
        if getattr(cls, "km", None):
            cls.km.close()

    def test_all_printable_ascii_is_typeable(self):
        missing = [chr(c) for c in range(32, 127) if not self.km.for_char(chr(c))]
        self.assertEqual(missing, [], f"cannot type: {missing}")

    def test_shift_is_required_for_capitals(self):
        lower = self.km.for_char("a")
        upper = self.km.for_char("A")
        self.assertEqual(lower[0], upper[0], "same physical key")
        self.assertEqual(lower[1], frozenset())
        self.assertNotEqual(upper[1], frozenset(), "capital needs a modifier")

    def test_essential_modifiers_resolve(self):
        self.assertEqual(self.km.missing_modifiers(), set())

    def test_virtual_keycodes_are_excluded(self):
        # LVL3/LVL5/ALT/META/SUPR/HYPR sit in the keycode range and report
        # keysyms, but no physical key produces them. Subtracting 8 from those
        # invents an evdev code that does nothing.
        for kc in range(
            self.km.lib.xkb_keymap_min_keycode(self.km.keymap),
            self.km.lib.xkb_keymap_max_keycode(self.km.keymap) + 1,
        ):
            if (self.km.key_name(kc) or "") in VIRTUAL_KEY_NAMES:
                evdev = kc - 8
                for entry in self.km.char_to_key.values():
                    self.assertNotEqual(entry[0], evdev)
                for entry in self.km.keysym_to_key.values():
                    self.assertNotEqual(entry[0], evdev)

    def test_keysym_aliases_resolve_to_the_same_key(self):
        for a, b in (("Page_Down", "Next"), ("Page_Up", "Prior"),
                     ("Enter", "Return"), ("Esc", "Escape")):
            with self.subTest(pair=(a, b)):
                self.assertIsNotNone(self.km.for_keysym(a), f"{a} unresolved")
                self.assertEqual(self.km.for_keysym(a), self.km.for_keysym(b))

    def test_named_navigation_keys_exist(self):
        for name in ("Return", "Tab", "Escape", "BackSpace", "Delete",
                     "Home", "End", "Left", "Right", "Up", "Down", "F5"):
            with self.subTest(name=name):
                self.assertIsNotNone(self.km.for_keysym(name))

    def test_rule_names_came_from_the_live_server(self):
        self.assertEqual(len(self.km.rule_names), 5)
        self.assertTrue(self.km.rule_names[2], "layout must not be empty")


class TestNewlineIsReturn(unittest.TestCase):
    def test_newline_resolves_to_return_not_linefeed(self):
        from cu.keyboard import Keyboard

        km = Keymap()
        kb = Keyboard.__new__(Keyboard)
        kb.km = km
        self.assertEqual(kb._entry_for("\n"), km.for_keysym("Return"))
        self.assertNotEqual(kb._entry_for("\n")[0], 101)  # KEY_LINEFEED
        self.assertEqual(kb._entry_for("a"), km.for_char("a"))


if __name__ == "__main__":
    unittest.main()
