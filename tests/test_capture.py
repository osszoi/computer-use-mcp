"""Frame arithmetic and the size invariant.

The live capture path is exercised by cu/roundtrip.py, which needs a real X
server. These tests need nothing and guard the parts whose failure is silent.
"""

import struct
import unittest
import zlib

from cu.capture import (
    MAX_LONG_EDGE,
    OVERVIEW_LONG_EDGE,
    CaptureError,
    Frame,
    png_size,
)


def fake_png(width, height):
    def chunk(tag, payload):
        return (
            struct.pack(">I", len(payload))
            + tag
            + payload
            + struct.pack(">I", zlib.crc32(tag + payload) & 0xFFFFFFFF)
        )

    ihdr = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    return b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", ihdr)


class TestPngSize(unittest.TestCase):
    def test_reads_ihdr(self):
        self.assertEqual(png_size(fake_png(1536, 432)), (1536, 432))
        self.assertEqual(png_size(fake_png(1280, 720)), (1280, 720))

    def test_rejects_non_png(self):
        with self.assertRaises(CaptureError):
            png_size(b"\xff\xd8\xff\xe0 this is a jpeg")

    def test_rejects_truncated(self):
        with self.assertRaises(CaptureError):
            png_size(b"\x89PNG\r\n\x1a\n")


class TestFrameResolution(unittest.TestCase):
    def test_one_to_one_zoom_is_origin_plus_pixel(self):
        f = Frame("f1", (2000, 400), 1.0, 1.0, 1280, 720, b"", "zoom")
        self.assertEqual(f.to_screen(0, 0), (2000, 400))
        self.assertEqual(f.to_screen(640, 360), (2640, 760))
        self.assertEqual(f.to_screen(1279, 719), (3279, 1119))

    def test_overview_scales_back_up(self):
        f = Frame("f2", (0, 0), 0.3, 0.3, 1536, 432, b"", "overview")
        self.assertEqual(f.to_screen(0, 0), (0, 0))
        self.assertEqual(f.to_screen(100, 50), (333, 167))
        # 1535 / 0.3 = 5116.67 -> 5117, still inside a 5120-wide screen
        x, y = f.to_screen(1535, 431)
        self.assertLess(x, 5120)
        self.assertLess(y, 1440)

    def test_out_of_bounds_is_an_error_not_a_clamp(self):
        # Clamping would silently move the click somewhere the model did not ask
        # for, which is the whole failure mode this design avoids.
        f = Frame("f1", (0, 0), 1.0, 1.0, 100, 100, b"", "zoom")
        for bad in ((100, 0), (0, 100), (-1, 0), (0, -1), (999, 999)):
            with self.subTest(point=bad), self.assertRaises(CaptureError):
                f.to_screen(*bad)

    def test_scale_property_is_the_x_axis(self):
        f = Frame("f1", (0, 0), 0.3, 0.3, 1536, 432, b"", "overview")
        self.assertEqual(f.scale, 0.3)

    def test_describe_carries_frame_id_origin_and_scale(self):
        f = Frame("f7", (2000, 400), 1.0, 1.0, 1280, 720, b"", "zoom")
        d = f.describe()
        for token in ("f7", "2000,400", "1280x720", "scale=1.0000"):
            self.assertIn(token, d)


class TestSizeInvariant(unittest.TestCase):
    def test_overview_edge_is_under_the_api_clamp(self):
        # Above MAX_LONG_EDGE something we do not control resizes the image and
        # the model returns coordinates in a space the server cannot compute.
        self.assertLessEqual(OVERVIEW_LONG_EDGE, MAX_LONG_EDGE)

    def test_overview_edge_divides_this_screen_exactly(self):
        # 5120 * 0.3 = 1536 and 1440 * 0.3 = 432, so the inverse is a clean
        # x10/3 with no half-pixel drift.
        self.assertEqual(5120 * 0.3, OVERVIEW_LONG_EDGE)
        self.assertEqual(1440 * 0.3, 432)

    def test_overview_is_cheaper_than_the_maximum(self):
        cheap = -(-OVERVIEW_LONG_EDGE // 28) * -(-432 // 28)
        dear = -(-MAX_LONG_EDGE // 28) * -(-441 // 28)
        self.assertLess(cheap, dear)


if __name__ == "__main__":
    unittest.main()
