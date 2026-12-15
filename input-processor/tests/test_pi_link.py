"""The Pi's connection when things drop: a missing address, a taken port, a second
Pi, a stalled link, a Pi that goes away. A fake Pi, and no broker."""

import errno
import os
import socket
import struct
import threading
import time
import types

import input_processor
import output
import pi_link
import pytest
from conftest import FakePi, wait_until
from converting import NEUTRAL_PACKET, NEUTRAL_VALUES, pack, to_pi_values
from input_gate import Reading
from input_processor import PERIOD_S, Sender, Settings, run
from pi_link import LISTEN_RETRY_WAITS_S, PiLink, PortTakenError

ON_WINDOWS = pytest.mark.skipif(os.name != "nt", reason="the port rules of Windows")
FORWARD_AXES = [0.0, -0.42, 0.0, 0.0]
FORWARD_VALUES = to_pi_values(FORWARD_AXES, [0] * 17)
FORWARD_PACKET = pack(FORWARD_VALUES)
OTHER_PACKET = pack(to_pi_values([0.0, 0.42, 0.0, 0.0], [0] * 17))


@pytest.fixture
def links():
    """Makes PiLinks, and closes them at the end."""
    made = []

    def make(host="127.0.0.1", port=0, **kwargs):
        lines = []
        link = PiLink(host, port, log=lines.append, **kwargs)
        link.lines = lines
        made.append(link)
        return link

    yield make
    for link in made:
        link.close()


def listener_on(port, reuse=False):
    """Another program listening on the port, as laptop_server.py does."""
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    if reuse:
        s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    s.bind(("127.0.0.1", port))
    s.listen(1)
    return s


def taken_port_error(error: OSError) -> bool:
    return error.errno in {errno.EADDRINUSE, errno.EACCES, 10048, 10013}


# The address doesn't exist (no cable), then it does.


class MissingAddress(socket.socket):
    """A socket that can't bind to the first few addresses it is asked for, as when
    the cable is out."""

    refusals = 0

    def bind(self, address):
        if MissingAddress.refusals > 0:
            MissingAddress.refusals -= 1
            raise OSError(errno.EADDRNOTAVAIL, "The requested address is not valid")
        super().bind(address)


@pytest.fixture
def cable(monkeypatch):
    """Makes the first N attempts to listen fail as they do with no cable."""

    def unplug(attempts: int):
        MissingAddress.refusals = attempts
        fake_socket_module = types.SimpleNamespace(**vars(socket))
        fake_socket_module.socket = MissingAddress
        monkeypatch.setattr(pi_link, "socket", fake_socket_module)

    yield unplug
    MissingAddress.refusals = 0


def test_a_missing_address_is_retried_after_1_2_4_8_then_10_s(links, cable, clock):
    waits = []
    cable(attempts=7)  # the first try, then six more

    def wait(seconds):
        waits.append(seconds)
        clock.sleep(seconds)

    link = links(wait=wait)
    link.start()  # doesn't raise, and doesn't block

    wait_until(lambda: link._listener is not None)
    assert waits == [1, 2, 4, 8, 10, 10, 10]
    assert LISTEN_RETRY_WAITS_S == (1, 2, 4, 8, 10)
    assert clock() == 1000 + sum(waits)
    # It says why, once, and then that it is listening.
    assert sum("Can't listen" in line for line in link.lines) == 1
    assert link.lines[-1].startswith("Waiting for the Pi to connect")

    pi = FakePi(link.port)
    wait_until(lambda: link.connected)
    pi.close()


def test_the_wait_starts_again_at_1_s_after_each_success(links, cable):
    waits = []
    cable(attempts=3)
    link = links(wait=waits.append)
    link.start()
    wait_until(lambda: link._listener is not None)
    assert waits == [1, 2, 4]

    MissingAddress.refusals = 2
    link._listener.close()  # broken: listening starts again, the same way
    wait_until(lambda: link._listener is not None and len(waits) == 6)
    assert waits[3:] == [1, 2, 4]


def test_a_real_missing_address_isnt_fatal(links):
    waits = []

    def wait(seconds):
        waits.append(seconds)
        time.sleep(0.01)

    # 192.0.2.1 is reserved for documentation, so no computer has it.
    link = links("192.0.2.1", 5005, wait=wait)
    link.start()
    wait_until(lambda: len(waits) >= 3)
    assert waits[:3] == [1, 2, 4]
    assert not link.connected
    assert link.send(NEUTRAL_PACKET) is False
    assert link.failure is None


def test_close_stops_the_retrying_at_once(links, cable):
    cable(attempts=1000)
    link = links()  # really waiting, 1 s then 2 s
    link.start()
    time.sleep(0.1)
    started = time.monotonic()
    link.close()
    assert time.monotonic() - started < 1
    assert not link._thread.is_alive()


def test_an_address_that_can_never_work_is_an_error_at_once(links):
    link = links("not an address")
    with pytest.raises(OSError):
        link.start()


# The port is taken.


@pytest.mark.parametrize("reuse", [False, True])
def test_a_taken_port_raises_and_isnt_retried(links, reuse, free_port):
    waits = []
    with listener_on(free_port, reuse):
        link = links(port=free_port, wait=waits.append)
        with pytest.raises(PortTakenError) as raised:
            link.start()
    assert "laptop_server.py" in str(raised.value)
    assert "second Input Processor" in str(raised.value)
    assert link._thread is None
    assert waits == []


@ON_WINDOWS
@pytest.mark.parametrize("other_reuses", [False, True])
def test_on_windows_a_second_listener_is_refused_whichever_started_first(
    links, free_port, other_reuses
):
    # The other program started first: it is refused.
    with listener_on(free_port, other_reuses):
        with pytest.raises(PortTakenError):
            links(port=free_port).start()

    # The Input Processor started first: the other one is refused.
    link = links(port=free_port)
    link.start()
    with pytest.raises(OSError) as raised:
        listener_on(free_port, other_reuses)
    assert taken_port_error(raised.value)
    # and is still listening
    pi = FakePi(free_port)
    wait_until(lambda: link.connected)
    pi.close()


def test_it_doesnt_set_so_reuseaddr_on_windows(links, monkeypatch):
    options = []
    real = socket.socket.setsockopt

    def record(self, level, name, *args):
        options.append((level, name))
        return real(self, level, name, *args)

    monkeypatch.setattr(socket.socket, "setsockopt", record)
    links().start()
    reused = (socket.SOL_SOCKET, socket.SO_REUSEADDR) in options
    assert reused == (os.name != "nt")


def test_run_exits_with_the_message_if_the_port_is_taken(free_port, capsys):
    settings = Settings(
        broker_host="127.0.0.1",
        broker_port=1,
        use_tls=False,
        pi_host="127.0.0.1",
        pi_port=free_port,
    )
    with listener_on(free_port):
        started = time.monotonic()
        assert run(settings) == 1
    assert time.monotonic() - started < 2
    output.flush()
    out = capsys.readouterr().out
    assert f"Can't listen for the Pi on 127.0.0.1:{free_port}" in out
    assert "already taken" in out
    assert "laptop_server.py or a second Input Processor" in out


def test_a_port_taken_later_is_fatal_and_not_retried(links, free_port):
    waiting, go = threading.Event(), threading.Event()
    waits, fatal = [], []

    def wait(seconds):
        waits.append(seconds)
        waiting.set()
        go.wait(3)

    link = links(port=free_port, wait=wait, on_fatal=lambda: fatal.append(True))
    link.start()
    link._listener.close()  # broken
    assert waiting.wait(3)
    with listener_on(free_port):
        go.set()
        wait_until(lambda: fatal)
        link._thread.join(2)
        assert not link._thread.is_alive()
    assert waits == [1]
    assert isinstance(link.failure, PortTakenError)
    assert any("Can't listen for the Pi" in line for line in link.lines)


def test_run_exits_non_zero_if_the_port_is_taken_while_running(
    free_port, monkeypatch, capsys
):
    waiting, go = threading.Event(), threading.Event()
    made = []

    class Breakable(PiLink):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            self._wait = lambda seconds: (waiting.set(), go.wait(3))
            made.append(self)

    monkeypatch.setattr(input_processor, "PiLink", Breakable)
    settings = Settings(
        broker_host="127.0.0.1",
        broker_port=1,
        use_tls=False,
        pi_host="127.0.0.1",
        pi_port=free_port,
    )
    result = {}
    thread = threading.Thread(target=lambda: result.update(code=run(settings)))
    thread.start()
    wait_until(lambda: made and made[0]._listener is not None)
    made[0]._listener.close()
    assert waiting.wait(3)
    with listener_on(free_port):
        go.set()
        thread.join(5)
    assert not thread.is_alive()
    assert result["code"] == 1
    assert "can't listen for the Pi" in capsys.readouterr().out


def test_a_broken_listener_is_started_again(links):
    link = links()
    link.start()
    port = link.port
    link._listener.close()
    wait_until(lambda: any("Stopped listening" in line for line in link.lines))
    # After its first wait, 1 s, it listens again on the same port.
    pi = FakePi_after(port, 3)
    wait_until(lambda: link.connected)
    assert link.send(FORWARD_PACKET)
    assert pi.read_packet() == pytest.approx(FORWARD_VALUES, abs=1e-6)
    pi.close()


def FakePi_after(port, seconds):
    deadline = time.monotonic() + seconds
    while True:
        try:
            return FakePi(port)
        except OSError:
            if time.monotonic() > deadline:
                raise
            time.sleep(0.05)


# A second Pi.


def test_the_newest_connection_replaces_the_old_one(links):
    link = links()
    link.start()
    first = FakePi(link.port)
    wait_until(lambda: link.connected)
    first_peer = link._peer
    assert link.send(FORWARD_PACKET)

    second = FakePi(link.port)
    wait_until(lambda: link._peer != first_peer)

    assert link.send(OTHER_PACKET)
    assert second.read_packet() == pytest.approx(
        struct.unpack("!14f", OTHER_PACKET[8:]), abs=1e-6
    )
    # The first got the packet sent before, then the connection was closed.
    assert first.read_packet() == pytest.approx(FORWARD_VALUES, abs=1e-6)
    assert first.read_until_closed() == []
    assert any("replacing the connection" in line for line in link.lines)
    first.close()
    second.close()


def test_nothing_old_goes_to_the_new_connection(links):
    link = links()
    link.start()
    first = SmallBufferPi(link.port)  # never reads
    wait_until(lambda: link.connected)
    sent = 0
    while link.send(FORWARD_PACKET):  # until the old Pi's link is full
        sent += 1
        assert sent < 5000
    assert link.send(FORWARD_PACKET) is False

    second = FakePi(link.port)
    wait_until(lambda: link.connected and link._unsent == b"")
    deadline = time.monotonic() + 2
    while not link.send(OTHER_PACKET):  # the newest connection's first packet
        assert time.monotonic() < deadline
        time.sleep(0.005)
    assert second.read_packet() == pytest.approx(
        struct.unpack("!14f", OTHER_PACKET[8:]), abs=1e-6
    )
    first.close()
    second.close()


def test_a_second_pi_replaces_one_that_was_just_unplugged(links):
    """A pulled cable doesn't close the connection, so the old one looks fine."""
    link = links()
    link.start()
    first = FakePi(link.port)  # still open, and silent: a dead link
    wait_until(lambda: link.connected)
    second = FakePi(link.port)
    wait_until(lambda: link._peer == second.sock.getsockname())
    assert link.send(FORWARD_PACKET)
    second.read_packet()
    first.close()
    second.close()


# A link that stalls.


class SmallBufferPi(FakePi):
    """A fake Pi that can hold only a few packets that it hasn't read yet. Over
    loopback, Windows would otherwise take thousands, which a real stalled link
    doesn't: it is the sender's own queue that is limited, and this stands in for
    the link."""

    def __init__(self, port: int, receive_buffer: int = 1024):
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self.sock.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, receive_buffer)
        self.sock.settimeout(2)
        self.sock.connect(("127.0.0.1", port))


class Counting:
    """The sending loop's gate. Each reading is one more than the one before, so a
    packet says when it was made."""

    def __init__(self):
        self.count = 0
        self.times = []

    def reading(self):
        self.count += 1
        self.times.append(time.monotonic())
        return Reading("k3f9a2", [0.1 + self.count * 0.001, 0, 0, 0], [0] * 17)


def count_of(values) -> int:
    return round((values[0] - 0.1) / 0.001)


def test_a_stalled_pi_costs_no_pace_and_few_old_packets(links):
    link = links()
    link.start()
    pi = SmallBufferPi(link.port)
    wait_until(lambda: link.connected)
    gate = Counting()
    sender = Sender(gate, link)
    stop = threading.Event()
    thread = threading.Thread(target=sender.run, args=(stop,))
    thread.start()
    received = []
    try:
        end = time.monotonic() + 0.5
        while time.monotonic() < end:
            received.append(pi.read_packet())
        before_stall = gate.count

        time.sleep(3)  # the Pi stops reading for 3 s
        made_by_resume = gate.count
        assert made_by_resume - before_stall > 120  # 150 at 20 ms

        end = time.monotonic() + 1.0
        while time.monotonic() < end:
            received.append(pi.read_packet())
    finally:
        stop.set()
        thread.join()

    # The sending loop kept its pace all through the stall.
    gaps = [b - a for a, b in zip(gate.times, gate.times[1:])]
    assert max(gaps) < 0.1
    assert sum(gaps) / len(gaps) == pytest.approx(PERIOD_S, abs=0.003)

    # Whole packets, in order, none twice (read_packet checks each one's length).
    counts = [count_of(values) for values in received]
    assert counts == sorted(set(counts))
    # Old packets arrive at once after the stall: at most about 50 of them.
    old = [c for c in counts if before_stall < c <= made_by_resume]
    assert len(old) <= 55
    # Then fresh ones: the last is no more than a few ticks old.
    assert counts[-1] >= gate.count - 5
    assert counts[-1] > made_by_resume


def test_a_packet_is_never_split_when_the_link_takes_part_of_it(links):
    class Trickle:
        """A link that takes only so many bytes at a time, then none."""

        def __init__(self):
            self.takes = []  # how many bytes each send takes; 0 means full
            self.stream = b""

        def send(self, data):
            take = self.takes.pop(0) if self.takes else len(data)
            if take == 0:
                raise BlockingIOError
            self.stream += data[:take]
            return min(take, len(data))

        def close(self):
            pass

    link = links()
    trickle = Trickle()
    link._connection = trickle
    packets = [pack(to_pi_values([i / 100, 0, 0, 0], [0] * 17)) for i in range(1, 9)]
    trickle.takes = [10, 0, 54, 7, 7, 0, 50, 64, 3]
    accepted = b""
    for packet in packets:
        if link.send(packet):
            accepted += packet
        # What the Pi has read is always a start of the packets taken, in order:
        # never a new packet beginning part-way through an old one.
        assert accepted.startswith(trickle.stream)
        assert len(trickle.stream) <= len(accepted)
    assert link.connected


# A Pi that goes away while driving.


class Driving:
    """A gate that is always driving forward."""

    def reading(self):
        return Reading("k3f9a2", FORWARD_AXES, [0] * 17)


def reset_connection(sock: socket.socket):
    """Closes as a Pi that crashes or loses power does: with a reset."""
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("ii", 1, 0))
    sock.close()


@pytest.mark.parametrize("how", ["closes", "resets"])
def test_a_pi_that_goes_while_driving_raises_nothing_and_the_next_gets_the_reading(
    links, how
):
    link = links()
    link.start()
    pi = FakePi(link.port)
    wait_until(lambda: link.connected)
    errors = []
    sender = Sender(Driving(), link)
    stop = threading.Event()

    def drive():
        try:
            sender.run(stop)
        except BaseException as error:
            errors.append(error)

    thread = threading.Thread(target=drive)
    thread.start()
    try:
        assert pi.read_packet() == pytest.approx(FORWARD_VALUES, abs=1e-6)
        if how == "closes":
            pi.close()
        else:
            reset_connection(pi.sock)
        wait_until(lambda: not link.connected)

        assert thread.is_alive()  # still sending, to nobody
        pi = FakePi(link.port)
        wait_until(lambda: link.connected)
        assert pi.read_packet() == pytest.approx(FORWARD_VALUES, abs=1e-6)
    finally:
        stop.set()
        thread.join()
        pi.close()
    assert errors == []
    assert sum("Pi disconnected" in line for line in link.lines) == 1
    assert NEUTRAL_VALUES != FORWARD_VALUES
