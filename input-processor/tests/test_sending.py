"""The sending loop and the Pi's connection, with a fake Pi and no broker."""

import json
import signal
import statistics
import threading
import time

import input_processor
import output
import pytest
from conftest import FakePi, controller_input, wait_until
from converting import NEUTRAL_VALUES, to_pi_values
from input_gate import IgnoredLog, InputGate, Reading
from input_processor import PERIOD_S, Sender, Settings, load_settings, run
from pi_link import PiLink

TOPIC = "rov/controller/input"
FORWARD = controller_input(
    axes=[0.0, -0.42, 0.0, 0.0], buttons=[0] * 6 + [0.75] + [0] * 10
)
FORWARD_VALUES = to_pi_values(FORWARD["axes"], FORWARD["buttons"])


def as_sent(values):
    """Values as the fake Pi reads them back."""
    return tuple(pytest.approx(v, abs=1e-6) for v in values)


class Rig:
    """A gate, a PiLink on a free port, a Sender, and a connected fake Pi."""

    def __init__(self, clock=time.monotonic, allow_test_input=False):
        self.lines = []
        self.ignored = IgnoredLog(self.lines.append, clock)
        self.gate = InputGate(allow_test_input, self.ignored, clock)
        self.pi_link = PiLink("127.0.0.1", 0, log=self.lines.append)
        self.pi_link.start()
        self.sender = Sender(self.gate, self.pi_link, logs=(self.ignored,), clock=clock)
        self.pi = FakePi(self.pi_link.port)
        wait_until(lambda: self.pi_link.connected)

    def close(self):
        self.pi.close()
        self.pi_link.close()


@pytest.fixture
def rig():
    r = Rig()
    yield r
    r.close()


@pytest.fixture
def clocked_rig(clock):
    r = Rig(clock)
    yield r
    r.close()


def test_the_pi_gets_neutral_before_any_input(rig):
    for _ in range(3):
        rig.sender.tick()
    assert [rig.pi.read_packet() for _ in range(3)] == [as_sent(NEUTRAL_VALUES)] * 3


def test_the_pi_gets_the_reading_converted(rig):
    rig.gate.offer(TOPIC, FORWARD)
    rig.sender.tick()
    assert rig.pi.read_packet() == as_sent(FORWARD_VALUES)


def test_only_the_latest_reading_is_sent_not_every_reading(rig):
    for seq in range(1, 11):
        rig.gate.offer(TOPIC, controller_input(seq=seq, axes=[seq / 10, 0, 0, 0]))
    rig.sender.tick()
    rig.sender.tick()
    expected = as_sent(to_pi_values([1.0, 0, 0, 0], [0] * 17))
    assert [rig.pi.read_packet(), rig.pi.read_packet()] == [expected, expected]


def test_499_ms_sends_the_reading_500_ms_sends_neutral(clocked_rig):
    rig = clocked_rig
    rig.gate.offer(TOPIC, FORWARD)
    rig.sender._clock.advance(0.499)
    rig.sender.tick()
    rig.sender._clock.advance(0.001)
    rig.sender.tick()
    rig.gate.offer(TOPIC, controller_input(seq=2, axes=[0.5, 0, 0, 0]))
    rig.sender.tick()
    assert [rig.pi.read_packet() for _ in range(3)] == [
        as_sent(FORWARD_VALUES),
        as_sent(NEUTRAL_VALUES),
        as_sent(to_pi_values([0.5, 0, 0, 0], [0] * 17)),
    ]


def test_state_changes_are_shown(clocked_rig, capsys):
    rig = clocked_rig
    rig.sender.tick()
    rig.gate.offer(TOPIC, FORWARD)
    rig.sender.tick()
    rig.sender.tick()
    rig.sender._clock.advance(0.5)
    rig.sender.tick()
    output.flush()
    lines = capsys.readouterr().out.splitlines()
    assert [line.split("  ", 1)[1] for line in lines if "TO PI" not in line] == [
        "No Controller Input yet: sending neutral",
        "Driving: session k3f9a2",
        "Stopped: no input accepted for 0.5 s, sending neutral",
    ]


def test_packets_are_64_bytes_about_20_ms_apart(rig):
    stop = threading.Event()
    rig.gate.offer(TOPIC, FORWARD)
    thread = threading.Thread(target=rig.sender.run, args=(stop,))
    thread.start()
    arrivals = []
    try:
        rig.pi.read_packet()
        start = time.monotonic()
        while time.monotonic() - start < 1.0:
            rig.pi.read_packet()  # checks the length and that it is whole
            arrivals.append(time.monotonic())
    finally:
        stop.set()
        thread.join()
    gaps = [b - a for a, b in zip(arrivals, arrivals[1:])]
    assert 45 <= len(arrivals) <= 52
    assert statistics.mean(gaps) == pytest.approx(PERIOD_S, abs=0.002)


def test_a_held_up_loop_doesnt_send_a_run_of_extra_packets(clock, monkeypatch):
    sent_at = []
    sender = Sender(gate=None, pi=None, clock=clock, sleep=clock.sleep)
    stop = threading.Event()

    def tick():
        sent_at.append(clock())
        if len(sent_at) == 10:
            clock.advance(1.0)  # held up for a second
        if len(sent_at) == 30:
            stop.set()

    monkeypatch.setattr(sender, "tick", tick)
    sender.run(stop)

    gaps = [b - a for a, b in zip(sent_at, sent_at[1:])]
    assert gaps[9] == pytest.approx(1.0)
    after = gaps[10:]
    assert all(gap == pytest.approx(PERIOD_S) for gap in after[1:])
    # 20 packets after the stall took 20 periods, give or take the first.
    assert sent_at[-1] - sent_at[10] == pytest.approx(19 * PERIOD_S, abs=PERIOD_S)


def test_a_pi_that_disconnects_can_connect_again(rig):
    rig.gate.offer(TOPIC, FORWARD)
    rig.sender.tick()
    rig.pi.read_packet()
    rig.pi.close()
    # Sending to a closed connection fails within a few packets, without raising.
    wait_until(lambda: (rig.sender.tick(), not rig.pi_link.connected)[1])
    assert any(line.startswith("Pi disconnected") for line in rig.lines)

    rig.pi = FakePi(rig.pi_link.port)
    wait_until(lambda: rig.pi_link.connected)
    rig.gate.offer(TOPIC, controller_input(seq=2, axes=FORWARD["axes"]))
    rig.sender.tick()
    assert rig.pi.read_packet() == as_sent(to_pi_values(FORWARD["axes"], [0] * 17))


def test_sending_with_no_pi_does_nothing(clock):
    link = PiLink("127.0.0.1", 0, log=lambda line: None)
    link.start()
    try:
        assert link.send(b"\0" * 64) is False
    finally:
        link.close()


def test_test_input_is_refused_with_config_json_and_accepted_with_local(monkeypatch):
    for name in ("MQTT_BROKER_HOST", "MQTT_BROKER_PORT", "MQTT_USE_TLS"):
        monkeypatch.delenv(name, raising=False)
    shipped = load_settings("src/config.json")
    local = load_settings("src/config.local.json")
    assert (shipped.allow_test_input, shipped.pi_host, shipped.pi_port) == (
        False,
        "10.0.0.1",
        5005,
    )
    assert (local.allow_test_input, local.pi_host) == (True, "127.0.0.1")
    for settings, accepted in ((shipped, False), (local, True)):
        gate = InputGate(settings.allow_test_input, IgnoredLog(lambda line: None))
        gate.offer(TOPIC, controller_input(source="fake"))
        assert (gate.reading() is not None) == accepted


def test_env_overrides_the_broker_settings(monkeypatch):
    monkeypatch.setenv("MQTT_BROKER_HOST", "broker.example")
    monkeypatch.setenv("MQTT_BROKER_PORT", "1883")
    monkeypatch.setenv("MQTT_USE_TLS", "false")
    monkeypatch.setenv("MQTT_TLS_CA_CERTS", "/ca.pem")
    settings = load_settings("src/config.json")
    assert (settings.broker_host, settings.broker_port) == ("broker.example", 1883)
    assert (settings.use_tls, settings.tls_ca_certs) == (False, "/ca.pem")


# Ending, through run(): a broker that isn't there, and a fake Pi.


def settings_for(port: int) -> Settings:
    # Port 1 on 127.0.0.1: nothing listens, so the subscriber keeps trying.
    return Settings(
        broker_host="127.0.0.1",
        broker_port=1,
        use_tls=False,
        pi_host="127.0.0.1",
        pi_port=port,
    )


def start_run(port, stop=None):
    result = {}
    thread = threading.Thread(
        target=lambda: result.setdefault("code", run(settings_for(port), stop))
    )
    thread.start()
    pi = None
    deadline = time.monotonic() + 3
    while pi is None:
        try:
            pi = FakePi(port)
        except OSError:
            if time.monotonic() > deadline:
                raise
            time.sleep(0.02)
    return thread, result, pi


def driving_always(monkeypatch):
    """The gate always has a reading, so every packet differs from neutral."""
    reading = Reading("k3f9a2", FORWARD["axes"], FORWARD["buttons"])
    monkeypatch.setattr(InputGate, "reading", lambda self: reading)


def test_a_normal_stop_sends_one_neutral_packet_and_closes(free_port, monkeypatch):
    driving_always(monkeypatch)
    stop = threading.Event()
    thread, result, pi = start_run(free_port, stop)
    pi.read_packet()
    started = time.monotonic()
    stop.set()
    packets = pi.read_until_closed()
    thread.join()
    assert time.monotonic() - started < 2
    assert result["code"] == 0
    assert packets[-1] == as_sent(NEUTRAL_VALUES)
    assert packets[:-1] == [as_sent(FORWARD_VALUES)] * (len(packets) - 1)


def test_an_error_in_the_loop_sends_neutral_and_exits_non_zero(
    free_port, monkeypatch, capsys
):
    driving_always(monkeypatch)
    ticks = []
    real_tick = Sender.tick

    def failing_tick(self):
        ticks.append(self._pi.connected)
        if sum(ticks) == 20:
            raise RuntimeError("something broke")
        real_tick(self)

    monkeypatch.setattr(Sender, "tick", failing_tick)
    thread, result, pi = start_run(free_port)
    packets = pi.read_until_closed()
    thread.join(timeout=3)
    assert result["code"] != 0
    assert packets[-1] == as_sent(NEUTRAL_VALUES)
    assert as_sent(FORWARD_VALUES) in packets
    output.flush()
    assert "something broke" in capsys.readouterr().out


def test_ctrl_c_sends_one_neutral_packet(free_port, monkeypatch):
    driving_always(monkeypatch)
    ticks = []
    real_tick = Sender.tick

    def interrupted_tick(self):
        ticks.append(self._pi.connected)
        if sum(ticks) == 20:
            raise KeyboardInterrupt
        real_tick(self)

    monkeypatch.setattr(Sender, "tick", interrupted_tick)
    thread, result, pi = start_run(free_port)
    packets = pi.read_until_closed()
    thread.join(timeout=3)
    assert result["code"] == 0
    assert packets[-1] == as_sent(NEUTRAL_VALUES)
    assert packets.count(as_sent(NEUTRAL_VALUES)) == 1


# Found in review.


def test_the_packet_is_sent_before_anything_is_printed(monkeypatch):
    """Printing can block. The reading must not go stale between being read and
    being sent."""
    events = []

    class RecordingPi:
        def send(self, packet):
            events.append("send")
            return True

    gate = InputGate(False, IgnoredLog(lambda line: None))
    gate.offer(TOPIC, FORWARD)
    monkeypatch.setattr(input_processor.output, "state_change", events.append)
    Sender(gate, RecordingPi()).tick()
    assert events == ["send", "Driving: session k3f9a2"]


def test_ctrl_c_part_way_through_a_send_drops_the_connection(rig, monkeypatch):
    """What went is unknown, so sending more could split a packet."""

    class Interrupted:
        def send(self, data):
            raise KeyboardInterrupt

        def close(self):
            pass

    monkeypatch.setattr(rig.pi_link, "_connection", Interrupted())
    with pytest.raises(KeyboardInterrupt):
        rig.pi_link.send(b"\0" * 64)
    assert not rig.pi_link.connected


@pytest.mark.parametrize("name", ["use_tls", "allow_test_input"])
@pytest.mark.parametrize("value", ["false", "true", 0, 1, None])
def test_a_true_or_false_setting_must_be_true_or_false(
    tmp_path, monkeypatch, name, value
):
    monkeypatch.delenv("MQTT_USE_TLS", raising=False)
    config = {"mqtt": {}, "pi": {}}
    (config["mqtt"] if name == "use_tls" else config)[name] = value
    path = tmp_path / "config.json"
    path.write_text(json.dumps(config))
    with pytest.raises(ValueError, match=name):
        load_settings(str(path))


def test_a_signal_says_which_one_stopped_it():
    assert input_processor._Signalled(signal.SIGTERM).why == "SIGTERM"
