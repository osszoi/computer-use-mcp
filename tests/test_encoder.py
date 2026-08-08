"""Absolute encoder arithmetic, without creating a device.

The full-sweep accuracy validation against the real X server lives in S2; this
covers the pure arithmetic so a refactor cannot silently break it.
"""

import unittest

from cu import _uapi as u


class FakeSession:
    """The encoder, lifted out of DriverSession so it can be tested headless."""

    def __init__(self, width, height):
        self.width = width
        self.height = height
        self._phase = 0

    def _encode(self, px, dim):
        frac = 0.35 if self._phase else 0.65
        code = int((px + frac) * u.ABS_CODE_RANGE / dim)
        return max(0, min(u.ABS_CODE_MAX, code))

    def codes_for(self, x, y):
        self._phase ^= 1
        return self._encode(x, self.width), self._encode(y, self.height)


class TestEncoder(unittest.TestCase):
    def setUp(self):
        self.s = FakeSession(5120, 1440)

    def test_encoder_matches_session_implementation(self):
        from cu.session import DriverSession

        real = DriverSession()
        real.width, real.height = 5120, 1440
        real._phase = self.s._phase
        for px in (0, 1, 2559, 5119):
            self.assertEqual(real._encode(px, 5120), self.s._encode(px, 5120))

    def test_stays_in_range(self):
        for x in (0, 1, 5118, 5119):
            for _ in range(2):
                cx, _cy = self.s.codes_for(x, 0)
                self.assertGreaterEqual(cx, 0)
                self.assertLessEqual(cx, u.ABS_CODE_MAX)

    def test_alternating_phase_changes_the_code(self):
        # The kernel silently drops an EV_ABS equal to the axis's last value, so
        # asking for the same pixel twice must still emit two distinct codes.
        first = self.s.codes_for(3200, 700)
        second = self.s.codes_for(3200, 700)
        self.assertNotEqual(first, second)

    def test_alternating_codes_stay_inside_the_same_pixel(self):
        width = 5120
        for px in (0, 1, 640, 3200, 5119):
            codes = {FakeSession(width, 1440)._encode(px, width) for _ in range(1)}
            s = FakeSession(width, 1440)
            a = s._encode(px, width)
            s._phase ^= 1
            b = s._encode(px, width)
            for code in (a, b):
                back = code * width // u.ABS_CODE_RANGE
                self.assertEqual(back, px, f"code {code} decodes to {back}, want {px}")
            del codes

    def test_resolution_independent(self):
        # The ABS range is fixed, so a resolution change never needs a new device.
        for w, h in ((5120, 1440), (3840, 2160), (1920, 1080)):
            s = FakeSession(w, h)
            for px in (0, w // 2, w - 1):
                code = s._encode(px, w)
                self.assertEqual(code * w // u.ABS_CODE_RANGE, px)

    def test_rejects_nothing_but_clamps_out_of_range(self):
        s = FakeSession(5120, 1440)
        self.assertEqual(s._encode(10**6, 5120), u.ABS_CODE_MAX)


if __name__ == "__main__":
    unittest.main()
