"""Converting Controller Input to the Pi's 14 values: every row of the table."""

import math
import struct

import pytest
from converting import (
    NAMES,
    NEUTRAL_PACKET,
    NEUTRAL_VALUES,
    pack,
    to_pi_values,
)

AT_REST = ([0.0] * 4, [0.0] * 17)


def convert(axes=None, buttons=None, **pressed) -> dict:
    """The Pi's values by name. pressed: button index as b<n>=value."""
    axes = list(axes or AT_REST[0])
    buttons = list(buttons or AT_REST[1])
    for name, value in pressed.items():
        buttons[int(name[1:])] = value
    return dict(zip(NAMES, to_pi_values(axes, buttons)))


def is_negative_zero(value: float) -> bool:
    return value == 0 and math.copysign(1, value) < 0


def test_neutral_is_triggers_at_minus_one_and_the_rest_zero():
    assert NEUTRAL_VALUES == (0.0,) * 4 + (-1.0, -1.0) + (0.0,) * 8
    assert not any(is_negative_zero(v) for v in NEUTRAL_VALUES)


def test_neutral_packet_is_exactly_what_the_pi_reads():
    assert NEUTRAL_PACKET == struct.pack("!Q14f", 56, *NEUTRAL_VALUES)
    assert len(NEUTRAL_PACKET) == 64


@pytest.mark.parametrize(
    "axes, expected",
    [
        ([0.5, 0, 0, 0], {"LX": 0.5}),
        ([0, -0.5, 0, 0], {"LY": -0.5}),
        ([0, 0, 0.5, 0], {"RX": -0.5}),
        ([0, 0, 0, -0.5], {"RY": 0.5}),
        ([1, -1, 1, -1], {"LX": 1, "LY": -1, "RX": -1, "RY": 1}),
    ],
)
def test_sticks_and_the_right_stick_is_negated(axes, expected):
    values = convert(axes=axes)
    for name in ("LX", "LY", "RX", "RY"):
        assert values[name] == expected.get(name, 0.0)


@pytest.mark.parametrize(
    "pressed, name, expected",
    [
        (0.0, "LT", -1.0),
        (0.5, "LT", 0.0),
        (1.0, "LT", 1.0),
        (0.25, "LT", -0.5),
        (0.0, "RT", -1.0),
        (0.75, "RT", 0.5),
        (1.0, "RT", 1.0),
    ],
)
def test_triggers_become_minus_one_to_one(pressed, name, expected):
    button = "b6" if name == "LT" else "b7"
    assert convert(**{button: pressed})[name] == expected


def test_no_deadzone_on_the_triggers():
    assert convert(b6=0.01)["LT"] == pytest.approx(-0.98)
    assert convert(b7=0.01)["RT"] == pytest.approx(-0.98)


@pytest.mark.parametrize(
    "button, name",
    [(4, "LB"), (5, "RB"), (0, "A"), (1, "B"), (2, "X"), (3, "Y")],
)
def test_buttons(button, name):
    values = convert(**{f"b{button}": 1})
    expected = dict(zip(NAMES, NEUTRAL_VALUES), **{name: 1.0})
    assert values == expected


@pytest.mark.parametrize(
    "pressed, dx, dy",
    [
        ({"b15": 1}, 1.0, 0.0),  # right
        ({"b14": 1}, -1.0, 0.0),  # left
        ({"b12": 1}, 0.0, 1.0),  # up
        ({"b13": 1}, 0.0, -1.0),  # down
        ({"b14": 1, "b15": 1}, 0.0, 0.0),  # opposite buttons cancel
        ({"b12": 1, "b13": 1}, 0.0, 0.0),
        ({"b12": 1, "b15": 1}, 1.0, 1.0),  # diagonal
    ],
)
def test_d_pad(pressed, dx, dy):
    values = convert(**pressed)
    assert (values["DX"], values["DY"]) == (dx, dy)
    assert not is_negative_zero(values["DX"]) and not is_negative_zero(values["DY"])


@pytest.mark.parametrize("button", [8, 9, 10, 11, 16])
def test_view_menu_stick_clicks_and_xbox_are_ignored(button):
    assert to_pi_values(AT_REST[0], [1 if i == button else 0 for i in range(17)]) == (
        NEUTRAL_VALUES
    )


@pytest.mark.parametrize(
    "value, expected",
    [
        (0.049, 0.0),
        (-0.049, 0.0),
        (0.04999, 0.0),
        (0.05, 0.05),
        (-0.05, -0.05),
        (0.051, 0.051),
    ],
)
def test_deadzone_edges_on_every_stick_axis(value, expected):
    for axis, name, sign in ((0, "LX", 1), (1, "LY", 1), (2, "RX", -1), (3, "RY", -1)):
        axes = [0.0] * 4
        axes[axis] = value
        assert convert(axes=axes)[name] == pytest.approx(sign * expected, abs=1e-7)


def test_never_negative_zero():
    cases = [
        ([-0.0, -0.0, -0.0, -0.0], [0.0] * 17),
        ([-0.01, -0.01, 0.01, 0.01], [0.0] * 17),
        ([0.0] * 4, [0.0] * 12 + [0.0, 1e-50, 0.0, 0.0, 0.0]),  # tiny D-pad down
        ([0.0] * 4, [0.0] * 14 + [1e-50, 0.0, 0.0]),  # tiny D-pad left
    ]
    for axes, buttons in cases:
        values = to_pi_values(axes, buttons)
        assert not any(is_negative_zero(v) for v in values), (axes, buttons)
        sent = struct.unpack("!Q14f", pack(values))[1:]
        assert not any(is_negative_zero(v) for v in sent), (axes, buttons)


def test_values_are_what_the_packet_holds():
    values = to_pi_values([0.123456789, -0.42, 0.3, -0.9], [0.333] * 17)
    assert struct.unpack("!Q14f", pack(values)) == (56, *values)
