"""Button and scroll semantics.

These are constants, but they encode two conventions that are easy to invert and
whose failure is silent. The integration proof lives in cu/selftest.py; this
pins the intent so a refactor cannot quietly flip a sign.
"""

import unittest

from cu import _uapi as u
from cu import session as S


class TestButtonMap(unittest.TestCase):
    def test_names_map_to_btn_codes(self):
        self.assertEqual(S.BUTTONS["left"], u.BTN_LEFT)
        self.assertEqual(S.BUTTONS["right"], u.BTN_RIGHT)
        self.assertEqual(S.BUTTONS["middle"], u.BTN_MIDDLE)

    def test_button_gap_clears_libinput_debounce(self):
        # libinput's spurious filter is 12ms and its bounce filter is 25ms.
        # Tripping the former latches the device into spurious-debounce mode for
        # the rest of its lifetime, so the gap must clear both with margin.
        self.assertGreater(S.BUTTON_GAP, 0.025)

    def test_button_gap_stays_under_gnome_double_click_threshold(self):
        # GNOME's default double-click time is 400ms; two of our clicks plus the
        # dwell in between must still register as a double click.
        self.assertLess(S.BUTTON_GAP + S.BUTTON_DWELL, 0.4)


class TestScrollConvention(unittest.TestCase):
    """The kernel and libinput disagree about which way is positive.

    Kernel REL_WHEEL_HI_RES: positive is away from the user, i.e. UP.
    libinput normalised value: positive is DOWN (and right).

    So a correct down-scroll emits -120 and libinput reports +15.
    """

    def test_down_emits_negative_hi_res(self):
        axis, sign = S.SCROLL_AXES["down"]
        self.assertEqual(axis, u.REL_WHEEL_HI_RES)
        self.assertEqual(sign, -1)

    def test_up_emits_positive_hi_res(self):
        axis, sign = S.SCROLL_AXES["up"]
        self.assertEqual(axis, u.REL_WHEEL_HI_RES)
        self.assertEqual(sign, 1)

    def test_right_emits_positive_horizontal(self):
        axis, sign = S.SCROLL_AXES["right"]
        self.assertEqual(axis, u.REL_HWHEEL_HI_RES)
        self.assertEqual(sign, 1)

    def test_left_emits_negative_horizontal(self):
        axis, sign = S.SCROLL_AXES["left"]
        self.assertEqual(axis, u.REL_HWHEEL_HI_RES)
        self.assertEqual(sign, -1)

    def test_vertical_and_horizontal_use_different_axes(self):
        self.assertNotEqual(
            S.SCROLL_AXES["up"][0], S.SCROLL_AXES["right"][0]
        )

    def test_one_detent_is_120_units(self):
        # libinput's hi-res contract. Sub-detent values are invisible to apps
        # that only handle X buttons 4/5 until they accumulate past an
        # increment of 15, so whole detents are the default.
        self.assertEqual(S.SCROLL_DETENT, 120)

    def test_all_four_directions_defined(self):
        self.assertEqual(set(S.SCROLL_AXES), {"up", "down", "left", "right"})


class TestPointerConfigNeutralisation(unittest.TestCase):
    def test_neutralises_both_hazards(self):
        # Left-handed swaps BTN_LEFT/BTN_RIGHT, turning every left_click into a
        # context menu. Natural scrolling inverts every scroll. Both are pushed
        # onto new devices by gnome-settings-daemon.
        import inspect

        from cu import backend_hypr, backend_x11

        self.assertIn("pin_pointer_config",
                      inspect.getsource(S.DriverSession.neutralize_pointer_config))
        x11 = inspect.getsource(backend_x11.X11Backend.pin_pointer_config)
        self.assertIn("Left Handed Enabled", x11)
        self.assertIn("Natural Scrolling Enabled", x11)
        hypr = inspect.getsource(backend_hypr.HyprlandBackend.pin_pointer_config)
        self.assertIn("left_handed", hypr)
        self.assertIn("natural_scroll", hypr)


if __name__ == "__main__":
    unittest.main()
