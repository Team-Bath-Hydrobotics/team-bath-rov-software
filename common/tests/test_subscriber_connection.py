"""Tests for MQTTSubscriber over a real connection, to a small fake broker.

test_subscriber.py calls the subscriber's functions directly, so it can't tell
whether anything really connects. These tests can.
"""

import json
import socket
import threading
import time

import pytest
from common.mqtt.subscriber import RETAINED
from paho.mqtt.client import Client
from test_subscriber import TOPIC, Harness, controller_input

CONNECT, PUBLISH, SUBSCRIBE, PINGREQ, DISCONNECT = 0x10, 0x30, 0x80, 0xC0, 0xE0
TLS_HANDSHAKE = 0x16


class FakeBroker:
    """Just enough of MQTT 3.1.1 to accept a subscriber and send it messages."""

    def __init__(self, port: int = 0):
        self.first_bytes = []
        self.connects = []
        self.subscriptions = []
        self.disconnects = 0
        self._connection = None
        self._listener = socket.create_server(("127.0.0.1", port))
        self.port = self._listener.getsockname()[1]
        threading.Thread(target=self._accept, daemon=True).start()

    def send(self, message: dict, retain: bool = False):
        topic = TOPIC.encode()
        body = len(topic).to_bytes(2, "big") + topic + json.dumps(message).encode()
        length, remaining = b"", len(body)
        while True:
            remaining, digit = divmod(remaining, 128)
            length += bytes([digit | 0x80 if remaining else digit])
            if not remaining:
                break
        self._connection.sendall(bytes([PUBLISH | retain]) + length + body)

    def send_broken_packet(self):
        """A message whose topic is said to be longer than the whole message."""
        self._connection.sendall(bytes([PUBLISH, 4]) + b"\x00\x10ab")

    def drop_connection(self):
        self._connection.shutdown(socket.SHUT_RDWR)

    def close(self):
        self._listener.close()
        if self._connection:
            self._connection.close()

    def _accept(self):
        while True:
            try:
                connection, _ = self._listener.accept()
            except OSError:
                return
            self._connection = connection
            try:
                self._serve(connection)
            except (OSError, EOFError):
                pass
            connection.close()

    def _serve(self, connection):
        def read(count):
            data = b""
            while len(data) < count:
                chunk = connection.recv(count - len(data))
                if not chunk:
                    raise EOFError
                data += chunk
            return data

        self.first_bytes.append(connection.recv(1, socket.MSG_PEEK)[0])
        if self.first_bytes[-1] != CONNECT:
            return
        while True:
            kind = read(1)[0] & 0xF0
            length, shift = 0, 0
            while True:
                digit = read(1)[0]
                length |= (digit & 0x7F) << shift
                shift += 7
                if not digit & 0x80:
                    break
            body = read(length)
            if kind == CONNECT:
                self.connects.append(self._read_connect(body))
                connection.sendall(b"\x20\x02\x00\x00")
            elif kind == SUBSCRIBE:
                self.subscriptions.append(self._take_text(body[2:])[0])
                connection.sendall(b"\x90\x03" + body[:2] + b"\x00")
            elif kind == PINGREQ:
                connection.sendall(b"\xd0\x00")
            elif kind == DISCONNECT:
                self.disconnects += 1
                return

    @staticmethod
    def _take_text(data: bytes) -> tuple[str, bytes]:
        """Returns the text at the start, which has its length first, and the rest."""
        end = 2 + int.from_bytes(data[:2], "big")
        return data[2:end].decode(), data[end:]

    def _read_connect(self, body: bytes) -> dict:
        texts, rest = [], body[10:]
        while rest:
            text, rest = self._take_text(rest)
            texts.append(text)
        return {
            "keepalive": int.from_bytes(body[8:10], "big"),
            "client_id": texts[0],
            "login": texts[1:],
        }


def wait_until(condition, seconds: float = 5):
    end = time.monotonic() + seconds
    while not condition():
        assert time.monotonic() < end, "timed out"
        time.sleep(0.01)


@pytest.fixture
def broker():
    broker = FakeBroker()
    yield broker
    broker.close()


@pytest.fixture
def started(broker):
    """Starts subscribers on the fake broker, and stops them afterwards."""
    harnesses = []

    def start(**options) -> Harness:
        harness = Harness(**{"broker_port": broker.port, **options})
        harnesses.append(harness)
        harness.subscriber.start()
        return harness

    yield start
    for harness in harnesses:
        harness.subscriber.stop()


def test_receives_then_recovers_from_a_dropped_connection(broker, started):
    harness = started()
    wait_until(lambda: broker.subscriptions == [TOPIC])
    assert harness.subscriber.connected

    broker.send(controller_input(seq=1))
    wait_until(lambda: len(harness.received) == 1)

    broker.drop_connection()
    wait_until(lambda: harness.events == ["connect", "disconnect"])
    assert not harness.subscriber.connected

    wait_until(lambda: broker.subscriptions == [TOPIC, TOPIC])
    broker.send(controller_input(seq=2))
    wait_until(lambda: len(harness.received) == 2)

    assert [message["seq"] for _, message in harness.received] == [1, 2]
    assert harness.events == ["connect", "disconnect", "connect"]
    assert harness.subscriber.connected


def test_connects_once_a_missing_broker_appears():
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    harness = Harness(broker_port=port)
    harness.subscriber.start()
    time.sleep(0.5)

    broker = FakeBroker(port)
    try:
        wait_until(lambda: broker.subscriptions == [TOPIC], seconds=15)
    finally:
        harness.subscriber.stop()
        broker.close()


def test_retained_message_is_rejected(broker, started):
    harness = started()
    wait_until(lambda: broker.subscriptions)

    broker.send(controller_input(seq=1), retain=True)
    broker.send(controller_input(seq=2))
    wait_until(lambda: harness.received)

    assert [message["seq"] for _, message in harness.received] == [2]
    assert [reason for _, reason, _ in harness.rejected] == [RETAINED]


def test_says_who_it_is_and_how_often_it_will_call(broker, started):
    started(client_id="input-processor-x1")
    wait_until(lambda: broker.connects)

    assert broker.connects == [
        {"client_id": "input-processor-x1", "keepalive": 10, "login": []}
    ]


def test_username_and_password_are_sent(broker, started):
    started(username="pilot", password="secret")
    wait_until(lambda: broker.connects)

    assert broker.connects[0]["login"] == ["pilot", "secret"]


def test_stop_tells_the_broker(broker, started):
    harness = started()
    wait_until(lambda: broker.subscriptions)

    harness.subscriber.stop()

    wait_until(lambda: broker.disconnects == 1)
    assert not harness.subscriber.connected


@pytest.mark.filterwarnings("ignore::pytest.PytestUnhandledThreadExceptionWarning")
def test_connected_is_false_once_receiving_has_died(broker, started):
    """A broken packet from the broker is one of the few things that still ends
    paho's thread."""
    harness = started()
    wait_until(lambda: broker.subscriptions)
    assert harness.subscriber.connected

    broker.send_broken_packet()

    wait_until(lambda: not harness.subscriber.connected)


# Settings


@pytest.fixture
def settings(monkeypatch):
    """What paho was told, by the name of the function it was told through."""
    told = {}

    def record(name):
        original = getattr(Client, name)

        def wrapper(self, *args, **kwargs):
            told[name] = args or kwargs
            if name != "tls_set":  # needs a real certificate file
                return original(self, *args, **kwargs)

        monkeypatch.setattr(Client, name, wrapper)

    for name in ("tls_set", "reconnect_delay_set"):
        record(name)
    monkeypatch.setattr(
        Client,
        "tls_insecure_set",
        lambda self, value: told.update(tls_insecure_set=value),
    )
    return told


def test_tls_is_used_when_asked_for(broker, started):
    started(use_tls=True)
    wait_until(lambda: broker.first_bytes)

    assert broker.first_bytes[0] == TLS_HANDSHAKE


@pytest.mark.parametrize("insecure", [False, True])
def test_tls_settings_are_passed_on(settings, insecure):
    Harness(use_tls=True, tls_ca_certs="root.pem", tls_insecure=insecure)

    assert settings["tls_set"] == {"ca_certs": "root.pem"}
    assert settings["tls_insecure_set"] is insecure


def test_certificates_are_checked_by_default(settings):
    Harness(use_tls=True)

    assert settings["tls_insecure_set"] is False


def test_retries_soon_at_first_and_then_every_ten_seconds(settings):
    Harness()

    assert settings["reconnect_delay_set"] == {"min_delay": 1, "max_delay": 10}
