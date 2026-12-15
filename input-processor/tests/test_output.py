"""What is printed, and that printing never holds up the sending loop."""

import threading
import time

import output
import pytest
from conftest import FakeClock, controller_input
from converting import to_pi_values
from input_gate import IgnoredLog, InputGate
from input_processor import PERIOD_S, Sender
from output import Printer, StatusLine

TOPIC = "rov/controller/input"
FORWARD = controller_input(
    axes=[0.0, -0.42, 0.0, 0.0], buttons=[0] * 6 + [0.75] + [0] * 10
)


class Collector:
    """A writer that keeps what it is given."""

    def __init__(self):
        self.lines = []

    def __call__(self, text):
        self.lines.append(text)


class Blocked:
    """A writer that waits, as a terminal that has stopped reading does."""

    def __init__(self):
        self.lines = []
        self.release = threading.Event()

    def __call__(self, text):
        self.release.wait(10)
        self.lines.append(text)


class StubPi:
    connected = True

    def __init__(self):
        self.sent = 0

    def send(self, packet):
        self.sent += 1
        return True


@pytest.fixture
def printed(monkeypatch):
    """Routes the module's output to a collector, through a real Printer."""
    writer = Collector()
    monkeypatch.setattr(output, "_printer", Printer(writer))
    yield writer
    output._printer.close(0.1)


def sender_rig(clock, **kwargs):
    gate = InputGate(False, IgnoredLog(lambda line: None, clock), clock)
    pi = StubPi()
    return gate, pi, Sender(gate, pi, clock=clock, **kwargs)


def texts(writer):
    return [line.split("  ", 1)[1] for line in writer.lines]


def test_one_line_per_state_change_with_its_reason_and_none_when_nothing_changes(
    printed,
):
    clock = FakeClock()
    gate, pi, sender = sender_rig(clock)
    for _ in range(5):
        sender.tick()
    gate.offer(TOPIC, FORWARD)
    for _ in range(5):
        sender.tick()
    clock.advance(0.5)
    for _ in range(5):
        sender.tick()
    output.flush()
    changes = [t for t in texts(printed) if "TO PI" not in t]
    assert changes == [
        "No Controller Input yet: sending neutral",
        "Driving: session k3f9a2",
        "Stopped: no input accepted for 0.5 s, sending neutral",
    ]


def test_every_packet_while_driving_has_a_line(printed):
    clock = FakeClock()
    gate, pi, sender = sender_rig(clock)
    gate.offer(TOPIC, FORWARD)
    for _ in range(7):
        sender.tick()
    output.flush()
    packets = [t for t in texts(printed) if t.startswith("TO PI")]
    assert len(packets) == 7
    assert packets[0] == output.format_packet(
        to_pi_values(FORWARD["axes"], FORWARD["buttons"])
    ).join(["TO PI  ", ""])


def test_while_stopped_only_the_first_neutral_packet_has_a_line(printed):
    clock = FakeClock()
    gate, pi, sender = sender_rig(clock)
    for _ in range(10):
        sender.tick()
    output.flush()
    assert len([t for t in texts(printed) if t.startswith("TO PI")]) == 1
    assert pi.sent == 10


def test_a_packet_line_names_the_14_values():
    line = output.format_packet(to_pi_values(FORWARD["axes"], FORWARD["buttons"]))
    assert line == (
        "LX +0.000 LY -0.420 RX +0.000 RY +0.000 LT +0.500 RT -1.000 "
        "LB 0 RB 0 DX 0 DY 0 A 0 B 0 X 0 Y 0"
    )


def test_a_status_line_every_10_seconds(printed):
    clock = FakeClock()
    status = StatusLine(
        lambda: "connected", lambda: "not connected", lambda: "sending neutral", clock
    )
    status.tick()
    clock.advance(9.9)
    status.tick()
    output.flush()
    assert printed.lines == []
    for _ in range(100):
        status.count()
    clock.advance(0.1)
    status.tick()
    status.tick()
    clock.advance(10)
    status.tick()
    output.flush()
    assert texts(printed) == [
        "STATUS  broker connected, Pi not connected, sending neutral, "
        "10.0 messages/s",
        "STATUS  broker connected, Pi not connected, sending neutral, "
        "0.0 messages/s",
    ]


def test_the_sender_prints_the_status_line_on_the_clock_it_is_given(printed):
    clock = FakeClock()
    status = StatusLine(lambda: "connected", lambda: "connected", lambda: "x", clock)
    gate, pi, sender = sender_rig(clock, status=status)
    sender.tick()
    clock.advance(10)
    sender.tick()
    output.flush()
    assert len([t for t in texts(printed) if t.startswith("STATUS")]) == 1


def test_blocked_output_doesnt_slow_the_sending_loop_and_no_state_change_is_lost(
    monkeypatch,
):
    writer = Blocked()
    monkeypatch.setattr(output, "_printer", Printer(writer, max_packets=10))
    gate = InputGate(False, IgnoredLog(lambda line: None))
    gate.offer(TOPIC, FORWARD)
    pi = StubPi()
    sender = Sender(gate, pi)
    stop = threading.Event()
    stamps = []
    real_send = pi.send

    def timed_send(packet):
        stamps.append(time.monotonic())
        return real_send(packet)

    pi.send = timed_send
    thread = threading.Thread(target=sender.run, args=(stop,))
    thread.start()
    time.sleep(0.6)
    output.state_change("a state change while blocked")
    time.sleep(0.2)
    stop.set()
    thread.join(2)
    assert not thread.is_alive()
    gaps = [b - a for a, b in zip(stamps, stamps[1:])]
    assert len(stamps) >= 0.8 / PERIOD_S * 0.8  # kept its pace
    assert max(gaps) < 0.1
    assert sum(gaps) / len(gaps) == pytest.approx(PERIOD_S, abs=0.006)
    writer.release.set()
    assert output.flush()
    lines = [line.split("  ", 1)[1] for line in writer.lines]
    packets = [line for line in lines if line.startswith("TO PI")]
    assert len(packets) < len(stamps)  # packet lines were dropped
    assert lines.count("Driving: session k3f9a2") == 1
    assert lines.count("a state change while blocked") == 1
    output._printer.close(0.1)


def test_what_is_waiting_at_exit_is_printed():
    writer = Collector()
    printer = Printer(writer)
    for number in range(50):
        printer.add(f"line {number}")
    printer.close()
    assert writer.lines == [f"line {number}" for number in range(50)]


def test_exit_waits_at_most_a_second_for_blocked_output():
    writer = Blocked()
    printer = Printer(writer)
    printer.add("stuck")
    printer.add("waiting")
    started = time.monotonic()
    printer.close()
    assert 0.9 < time.monotonic() - started < 1.5
    writer.release.set()


def test_a_writer_that_raises_doesnt_stop_the_printing():
    seen = []

    def write(text):
        seen.append(text)
        if text == "bad":
            raise OSError

    printer = Printer(write)
    printer.add("bad")
    printer.add("good")
    printer.close()
    assert seen == ["bad", "good"]


def test_shown_makes_text_safe_and_short():
    assert output.shown("a\x1b[2Jb\n") == "a\\x1b[2Jb\\n"
    assert output.shown("x" * 100).endswith("...")
