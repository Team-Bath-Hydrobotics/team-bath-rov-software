"""Shared helpers: a clock the tests move by hand, and a fake Pi.

The fake Pi connects over 127.0.0.1 and reads whole packets, as the Pi's RovBroker
does. No broker is used: messages are passed straight to the code.
"""

import socket
import struct
import sys
import time
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent / "src"))

HEADER = struct.Struct("!Q")
VALUES = struct.Struct("!14f")


class FakeClock:
    """time.monotonic, moved by hand. sleep() moves it too."""

    def __init__(self, now: float = 1000.0):
        self.now = now

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float):
        self.now += seconds

    sleep = advance


class FakePi:
    """Connects like the Pi and reads its packets: a length, then the values."""

    def __init__(self, port: int):
        self.sock = socket.create_connection(("127.0.0.1", port), timeout=2)

    def read_packet(self, timeout: float = 2.0) -> tuple:
        """The next packet's 14 values. Fails the test unless the length is 56."""
        self.sock.settimeout(timeout)
        (length,) = HEADER.unpack(self._read_exactly(HEADER.size))
        assert length == 56
        return VALUES.unpack(self._read_exactly(length))

    def read_until_closed(self, timeout: float = 3.0) -> list:
        """Every packet until the connection closes."""
        packets = []
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            try:
                packets.append(self.read_packet(deadline - time.monotonic()))
            except EOFError:
                return packets
        raise AssertionError("the connection wasn't closed")

    def close(self):
        self.sock.close()

    def _read_exactly(self, n: int) -> bytes:
        data = b""
        while len(data) < n:
            chunk = self.sock.recv(n - len(data))
            if not chunk:
                if data:
                    raise AssertionError("connection closed part-way through a packet")
                raise EOFError
            data += chunk
        return data


def wait_until(condition, timeout: float = 2.0):
    deadline = time.monotonic() + timeout
    while not condition():
        if time.monotonic() > deadline:
            raise AssertionError("timed out")
        time.sleep(0.005)


def controller_input(**changes) -> dict:
    """A valid Controller Input message, as the subscriber passes it on."""
    message = {
        "timestamp": 1795880000.123,
        "seq": 1,
        "session_id": "k3f9a2",
        "source": "gamepad",
        "axes": [0.0, 0.0, 0.0, 0.0],
        "buttons": [0] * 17,
    }
    message.update(changes)
    return message


@pytest.fixture
def clock():
    return FakeClock()


@pytest.fixture
def free_port():
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@pytest.fixture(autouse=True)
def _nothing_left_to_print():
    """Output is printed on its own thread: finish a test's lines before the next
    test starts, so they can't turn up in its captured output."""
    import output

    yield
    output.flush()
