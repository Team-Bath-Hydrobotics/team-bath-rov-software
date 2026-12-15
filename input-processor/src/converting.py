"""Turns Controller Input into the 14 values the Pi's code reads, and packs them.

The Pi gets the same values the old laptop program sent it. What each control means,
and which way the ROV moves, is decided on the Pi.
"""

import struct

# The Pi's names for its 14 values, in order.
NAMES = ("LX", "LY", "RX", "RY", "LT", "RT", "LB", "RB", "DX", "DY", "A", "B", "X", "Y")

# A stick value closer to zero than this becomes 0. None on the triggers.
DEADZONE = 0.05

# uint64 length, then 14 big-endian float32. The Pi drops the connection on any other
# length.
PACKET = struct.Struct("!Q14f")
PACKET_LENGTH = PACKET.size - 8  # 56: the length the Pi expects in the header
FLOAT32S = struct.Struct("14f")


def to_pi_values(axes: list, buttons: list) -> tuple:
    """Returns the Pi's 14 values for one Controller Input reading.

    axes: 4 numbers, -1 to 1. buttons: 17 numbers, 0 to 1.
    """
    a, b = axes, buttons
    values = (
        _stick(a[0]),  # LX
        _stick(a[1]),  # LY
        # The right stick is negated because the Pi has always been sent it that
        # way. Don't "fix" it: pitch and yaw would reverse.
        _stick(-a[2]),  # RX
        _stick(-a[3]),  # RY
        2 * b[6] - 1,  # LT
        2 * b[7] - 1,  # RT
        b[4],  # LB
        b[5],  # RB
        b[15] - b[14],  # D-pad X: right is +1
        b[12] - b[13],  # D-pad Y: up is +1
        b[0],  # A
        b[1],  # B
        b[2],  # X
        b[3],  # Y
    )
    # Rounded to float32 first, as sent: a tiny negative value becomes -0.0 there.
    # Adding 0.0 then turns -0.0 into 0.0, so it is never sent.
    return tuple(value + 0.0 for value in FLOAT32S.unpack(FLOAT32S.pack(*values)))


def _stick(value: float) -> float:
    return 0.0 if abs(value) < DEADZONE else value


# Everything at rest: triggers released are -1, so this isn't 14 zeros. Buttons 8, 9,
# 10, 11 and 16 have no slot in the packet.
NEUTRAL_VALUES = to_pi_values([0.0] * 4, [0.0] * 17)


def pack(values: tuple) -> bytes:
    """The 64 bytes the Pi reads for one set of 14 values."""
    return PACKET.pack(PACKET_LENGTH, *values)


NEUTRAL_PACKET = pack(NEUTRAL_VALUES)
