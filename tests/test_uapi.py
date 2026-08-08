"""Re-derive the uinput ABI from _IOC arithmetic and assert our constants match.

This is the regression test for the day a header or an architecture assumption
changes underneath us. Stdlib only -- no pytest required:

    python3 -m unittest discover -s tests -v
"""

import struct
import unittest

from cu import _uapi as u

_IOC_NONE = 0
_IOC_WRITE = 1
_IOC_READ = 2
UINPUT_IOCTL_BASE = ord("U")


def _IOC(direction, type_, nr, size):
    return (direction << 30) | (size << 16) | (type_ << 8) | nr


def _IO(type_, nr):
    return _IOC(_IOC_NONE, type_, nr, 0)


def _IOW(type_, nr, size):
    return _IOC(_IOC_WRITE, type_, nr, size)


SIZEOF_INT = 4
SIZEOF_UINPUT_SETUP = 92
SIZEOF_UINPUT_ABS_SETUP = 28


class TestIoctlNumbers(unittest.TestCase):
    def test_dev_create(self):
        self.assertEqual(u.UI_DEV_CREATE, _IO(UINPUT_IOCTL_BASE, 1))

    def test_dev_destroy(self):
        self.assertEqual(u.UI_DEV_DESTROY, _IO(UINPUT_IOCTL_BASE, 2))

    def test_dev_setup(self):
        self.assertEqual(
            u.UI_DEV_SETUP, _IOW(UINPUT_IOCTL_BASE, 3, SIZEOF_UINPUT_SETUP)
        )

    def test_abs_setup(self):
        self.assertEqual(
            u.UI_ABS_SETUP, _IOW(UINPUT_IOCTL_BASE, 4, SIZEOF_UINPUT_ABS_SETUP)
        )

    def test_set_bits(self):
        for nr, const in (
            (100, u.UI_SET_EVBIT),
            (101, u.UI_SET_KEYBIT),
            (102, u.UI_SET_RELBIT),
            (103, u.UI_SET_ABSBIT),
            (110, u.UI_SET_PROPBIT),
        ):
            with self.subTest(nr=nr):
                self.assertEqual(const, _IOW(UINPUT_IOCTL_BASE, nr, SIZEOF_INT))

    def test_get_sysname_is_length_parameterised(self):
        for length in (16, 64, 256):
            with self.subTest(length=length):
                self.assertEqual(
                    u.UI_GET_SYSNAME(length),
                    _IOC(_IOC_READ, UINPUT_IOCTL_BASE, 44, length),
                )


class TestStructLayout(unittest.TestCase):
    def test_input_event_is_24_bytes(self):
        # The trap: '<llHHi' is 16, because '<' forces standard sizes where l is
        # 4 bytes. The only symptom is EINVAL on os.write.
        self.assertEqual(struct.calcsize(u.EVENT_FMT), 24)
        self.assertEqual(struct.calcsize("<llHHi"), 16)

    def test_uinput_setup_is_92_bytes(self):
        self.assertEqual(struct.calcsize(u.SETUP_FMT), SIZEOF_UINPUT_SETUP)

    def test_uinput_abs_setup_is_28_bytes(self):
        self.assertEqual(struct.calcsize(u.ABS_SETUP_FMT), SIZEOF_UINPUT_ABS_SETUP)

    def test_abs_setup_has_the_u16_filler(self):
        # struct uinput_abs_setup is { __u16 code; /* __u16 filler */ input_absinfo }
        # and input_absinfo is { value, minimum, maximum, fuzz, flat, resolution }
        packed = struct.pack(u.ABS_SETUP_FMT, u.ABS_Y, 0, 0, 0, 65535, 0, 0, 0)
        self.assertEqual(len(packed), SIZEOF_UINPUT_ABS_SETUP)
        self.assertEqual(struct.unpack("<H", packed[0:2])[0], u.ABS_Y)
        self.assertEqual(struct.unpack("<H", packed[2:4])[0], 0, "filler must be zero")
        self.assertEqual(struct.unpack("<i", packed[4:8])[0], 0, "value")
        self.assertEqual(struct.unpack("<i", packed[8:12])[0], 0, "minimum")
        self.assertEqual(struct.unpack("<i", packed[12:16])[0], 65535, "maximum")

    def test_pack_event_round_trip(self):
        raw = u.pack_event(u.EV_ABS, u.ABS_Y, 12345)
        _, _, etype, code, value = struct.unpack(u.EVENT_FMT, raw)
        self.assertEqual((etype, code, value), (u.EV_ABS, u.ABS_Y, 12345))


class TestEventCodes(unittest.TestCase):
    def test_button_codes(self):
        self.assertEqual((u.BTN_LEFT, u.BTN_RIGHT, u.BTN_MIDDLE), (0x110, 0x111, 0x112))

    def test_hi_res_wheel_codes(self):
        self.assertEqual(u.REL_WHEEL_HI_RES, 11)
        self.assertEqual(u.REL_HWHEEL_HI_RES, 12)

    def test_abs_code_range_is_a_power_of_two(self):
        # scale_axis() divides by max-min+1, so the range must be 65536, not 65535
        self.assertEqual(u.ABS_CODE_RANGE, 65536)
        self.assertEqual(u.ABS_CODE_MAX, 65535)


if __name__ == "__main__":
    unittest.main()
