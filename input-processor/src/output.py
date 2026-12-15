"""Everything the Input Processor prints. One function per kind of line.

In this build state changes print directly, and status and packet lines print
nothing. Build 4 moves printing to its own thread, so that a terminal that has
stopped reading can't hold up the sending loop. The functions keep their shape.
"""

import sys
import time

from converting import NAMES

# The longest session id shown. The web app's are a few characters.
MAX_SHOWN = 40


def state_change(text: str):
    """A line for a change of state, an ignored message, or an error. Never dropped."""
    _print(f"{_now()}  {text}")


def status(broker: str, pi: str, state: str, messages_per_second: float):
    """The line printed every 10 s. Nothing in this build."""


def packet(values: tuple):
    """One line for a packet sent to the Pi, its 14 values named. Nothing in this
    build."""


def format_packet(values: tuple) -> str:
    """The 14 values as the packet line shows them, such as LX +0.000 ... LB 0."""
    parts = []
    for name, value in zip(NAMES, values):
        if name in ("LX", "LY", "RX", "RY", "LT", "RT"):
            parts.append(f"{name} {value:+.3f}")
        else:
            parts.append(f"{name} {value:g}")
    return " ".join(parts)


def shown(text: str, limit: int = MAX_SHOWN) -> str:
    """Text from a message, made safe to print: short, and no control characters."""
    text = str(text)
    short = text[:limit] + ("..." if len(text) > limit else "")
    return short.encode("unicode_escape").decode("ascii")


def _now() -> str:
    now = time.time()
    return (
        time.strftime("%H:%M:%S", time.localtime(now)) + f".{int(now % 1 * 1000):03d}"
    )


def _print(text: str):
    """Prints, escaping what the output can't show, and never raises."""
    try:
        encoding = sys.stdout.encoding or "utf-8"
        print(text.encode(encoding, "backslashreplace").decode(encoding), flush=True)
    except Exception:
        pass
