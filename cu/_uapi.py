"""Linux input/uinput ABI constants.

Every ioctl number and struct size here was emitted by gcc against
/usr/include/linux/uinput.h on the target machine, not hand-derived.
See tests/test_uapi.py, which re-derives them from _IOC arithmetic.
"""

import struct

EV_SYN = 0x00
EV_KEY = 0x01
EV_REL = 0x02
EV_ABS = 0x03

SYN_REPORT = 0x00

ABS_X = 0x00
ABS_Y = 0x01

REL_HWHEEL = 0x06
REL_WHEEL = 0x08
REL_WHEEL_HI_RES = 0x0B
REL_HWHEEL_HI_RES = 0x0C

BTN_LEFT = 0x110
BTN_RIGHT = 0x111
BTN_MIDDLE = 0x112

INPUT_PROP_POINTER = 0x00

BUS_USB = 0x03
UINPUT_MAX_NAME_SIZE = 80

UI_DEV_CREATE = 0x5501
UI_DEV_DESTROY = 0x5502
UI_DEV_SETUP = 0x405C5503
UI_ABS_SETUP = 0x401C5504
UI_SET_EVBIT = 0x40045564
UI_SET_KEYBIT = 0x40045565
UI_SET_RELBIT = 0x40045566
UI_SET_ABSBIT = 0x40045567
UI_SET_PROPBIT = 0x4004556E

_UI_GET_SYSNAME_BASE = 0x8000552C


def UI_GET_SYSNAME(length: int) -> int:
    return _UI_GET_SYSNAME_BASE | (length << 16)


EVENT_FMT = "<qqHHi"
SETUP_FMT = "<HHHH80sI"
ABS_SETUP_FMT = "<HHiiiiii"

EVENT_SIZE = struct.calcsize(EVENT_FMT)

# '<llHHi' is 16 here because '<' forces standard sizes where l is 4 bytes.
# Getting this wrong surfaces only as EINVAL on os.write, miles from the cause.
assert EVENT_SIZE == 24, f"struct input_event must be 24 bytes on x86-64, got {EVENT_SIZE}"
assert struct.calcsize(SETUP_FMT) == 92, "struct uinput_setup must be 92 bytes"
assert struct.calcsize(ABS_SETUP_FMT) == 28, "struct uinput_abs_setup must be 28 bytes"

ABS_CODE_MAX = 65535
ABS_CODE_RANGE = ABS_CODE_MAX + 1

UINPUT_PATH = "/dev/uinput"


def pack_event(etype: int, code: int, value: int) -> bytes:
    return struct.pack(EVENT_FMT, 0, 0, etype, code, value)
