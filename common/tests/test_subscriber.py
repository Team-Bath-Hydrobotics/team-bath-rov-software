"""Tests for MQTTSubscriber and the Controller Input schema, without a connection.

Messages and connection events are passed to the functions paho would call, with
the arguments paho passes. If one of those raises, paho's thread ends and nothing
more is received, so "doesn't raise" is part of what is tested.
"""

import io
import json
import socket
import sys
import time

import pytest
from common.mqtt.subscriber import (
    NO_SCHEMA,
    NOT_JSON,
    RETAINED,
    SCHEMA_MISMATCH,
    TOO_BIG,
    MQTTSubscriber,
)
from paho.mqtt.client import ConnectFlags, DisconnectFlags, MQTTMessage
from paho.mqtt.packettypes import PacketTypes
from paho.mqtt.reasoncodes import ReasonCode

TOPIC = "rov/controller/input"


def controller_input(**changes) -> dict:
    message = {
        "timestamp": 1795880000.123,
        "seq": 4821,
        "session_id": "k3f9a2",
        "source": "gamepad",
        "axes": [0.0, -0.42, 0.0, 0.0],
        "buttons": [0, 0, 0, 0, 0, 0, 0.75, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0],
    }
    message.update(changes)
    return message


def without(field: str) -> dict:
    message = controller_input()
    del message[field]
    return message


class Harness:
    """A subscriber that records what it tells its caller."""

    def __init__(self, **options):
        self.received = []
        self.rejected = []
        self.events = []
        settings = {
            "broker_host": "127.0.0.1",
            "broker_port": 1883,
            "client_id": "test",
            "topics": [TOPIC],
            "on_message": lambda topic, message: self.received.append((topic, message)),
            "on_connect": lambda: self.events.append("connect"),
            "on_disconnect": lambda reason: self.events.append("disconnect"),
            "on_rejected": lambda topic, reason, detail: self.rejected.append(
                (topic, reason, detail)
            ),
        }
        settings.update(options)
        self.subscriber = MQTTSubscriber(**settings)
        self.client = self.subscriber.client

    def deliver(self, payload, topic: str = TOPIC, retain: bool = False):
        if not isinstance(payload, bytes):
            payload = json.dumps(payload).encode()
        message = MQTTMessage(topic=topic.encode())
        message.payload = payload
        message.retain = retain
        self.client.on_message(self.client, None, message)

    def connect(self, reason: str = "Success"):
        code = ReasonCode(PacketTypes.CONNACK, reason)
        self.client.on_connect(self.client, None, ConnectFlags(False), code, None)

    def lose_connection(self):
        code = ReasonCode(PacketTypes.DISCONNECT, "Unspecified error")
        self.client.on_disconnect(self.client, None, DisconnectFlags(False), code, None)


@pytest.fixture
def harness():
    return Harness()


@pytest.fixture
def subscriptions(harness, monkeypatch):
    """The topics asked for, in order, without a connection to ask over."""
    asked_for = []
    monkeypatch.setattr(
        harness.client, "subscribe", lambda topic, *args, **kw: asked_for.append(topic)
    )
    return asked_for


# Good messages


def test_valid_message_reaches_the_caller_once_and_parsed(harness):
    harness.deliver(controller_input())

    assert harness.received == [(TOPIC, controller_input())]
    assert harness.rejected == []


@pytest.mark.parametrize(
    "message",
    [
        controller_input(battery=0.5),
        controller_input(source="fake"),
        controller_input(seq=0),
        controller_input(axes=[-1, 1, -1.0, 1.0], buttons=[0, 1] * 8 + [1.0]),
    ],
    ids=["unknown extra field", "fake source", "first seq", "limits"],
)
def test_other_valid_messages_are_accepted(harness, message):
    harness.deliver(message)

    assert harness.received == [(TOPIC, message)]
    assert harness.rejected == []


# Bad messages


def raw(old: str, new: str) -> bytes:
    """A valid message with a piece of its JSON text replaced."""
    text = json.dumps(controller_input())
    assert old in text
    return text.replace(old, new, 1).encode()


BAD_MESSAGES = {
    "not JSON": b"hello",
    "empty": b"",
    "cut short": json.dumps(controller_input()).encode()[:-5],
    "not UTF-8": b'{"session_id": "\xff\xfe"}',
    "nested too deeply": b"[" * 5000,
    "not an object": [1, 2, 3],
    "missing timestamp": without("timestamp"),
    "missing seq": without("seq"),
    "missing session_id": without("session_id"),
    "missing source": without("source"),
    "missing axes": without("axes"),
    "missing buttons": without("buttons"),
    "3 axes": controller_input(axes=[0] * 3),
    "5 axes": controller_input(axes=[0] * 5),
    "16 buttons": controller_input(buttons=[0] * 16),
    "18 buttons": controller_input(buttons=[0] * 18),
    "axis above 1": controller_input(axes=[0, 1.01, 0, 0]),
    "axis below -1": controller_input(axes=[0, -1.01, 0, 0]),
    "button above 1": controller_input(buttons=[1.01] + [0] * 16),
    "button below 0": controller_input(buttons=[-0.01] + [0] * 16),
    "true as an axis": controller_input(axes=[True, 0, 0, 0]),
    "true as a button": controller_input(buttons=[True] + [0] * 16),
    "true as seq": controller_input(seq=True),
    "text as an axis": controller_input(axes=["0", 0, 0, 0]),
    "null axis": controller_input(axes=[None, 0, 0, 0]),
    "negative seq": controller_input(seq=-1),
    "fractional seq": controller_input(seq=1.5),
    "empty session_id": controller_input(session_id=""),
    "unknown source": controller_input(source="keyboard"),
    "NaN axis": raw("-0.42", "NaN"),
    "infinite axis": raw("-0.42", "Infinity"),
    "minus infinite axis": raw("-0.42", "-Infinity"),
    "NaN timestamp": raw("1795880000.123", "NaN"),
    "infinite timestamp": raw("1795880000.123", "Infinity"),
    "timestamp too big for a float": raw("1795880000.123", "1e999"),
}


@pytest.mark.parametrize("bad", BAD_MESSAGES.values(), ids=BAD_MESSAGES.keys())
def test_bad_message_is_reported_and_the_next_still_arrives(harness, bad):
    harness.deliver(bad)

    assert harness.received == []
    assert len(harness.rejected) == 1
    assert harness.rejected[0][0] == TOPIC

    harness.deliver(controller_input())

    assert harness.received == [(TOPIC, controller_input())]
    assert len(harness.rejected) == 1


def test_rejections_of_one_kind_share_a_reason(harness):
    """So the caller can count them, whatever the values were."""
    harness.deliver(controller_input(axes=[2, 0, 0, 0]))
    harness.deliver(controller_input(axes=[0, 3, 0, 0]))
    harness.deliver(b"hello")

    reasons = [reason for _, reason, _ in harness.rejected]
    details = [detail for _, _, detail in harness.rejected]
    assert reasons == [SCHEMA_MISMATCH, SCHEMA_MISMATCH, NOT_JSON]
    assert "axes[0]" in details[0]
    assert "axes[1]" in details[1]


def test_long_bad_value_is_not_repeated_in_full(harness):
    harness.deliver(controller_input(source="x" * 9000))

    assert len(harness.rejected[0][2]) < 1000


def test_topic_with_no_schema_does_not_stop_receiving(harness):
    harness.deliver(controller_input(), topic="some/other/topic")
    harness.deliver(controller_input())

    assert harness.rejected == [("some/other/topic", NO_SCHEMA, "")]
    assert harness.received == [(TOPIC, controller_input())]


def test_oversized_message_is_rejected_without_being_read(harness):
    """Checking a million axes takes seconds, and real input waits meanwhile."""
    payload = json.dumps(controller_input(axes=[0] * 1_000_000)).encode()

    started = time.monotonic()
    harness.deliver(payload)
    took = time.monotonic() - started
    harness.deliver(controller_input())

    assert took < 0.1
    assert [reason for _, reason, _ in harness.rejected] == [TOO_BIG]
    assert len(harness.received) == 1


def test_size_limit_can_be_changed():
    size = len(json.dumps(controller_input()).encode())
    exact = Harness(max_payload_bytes=size)
    too_small = Harness(max_payload_bytes=size - 1)

    exact.deliver(controller_input())
    too_small.deliver(controller_input())

    assert len(exact.received) == 1
    assert len(too_small.rejected) == 1


def test_retained_message_is_rejected_and_the_next_still_arrives(harness):
    """The broker replays it at every connect, however old it is."""
    harness.deliver(controller_input(seq=1), retain=True)
    harness.deliver(controller_input(seq=2))

    assert [reason for _, reason, _ in harness.rejected] == [RETAINED]
    assert [message["seq"] for _, message in harness.received] == [2]


def test_rejected_function_is_optional(capsys):
    harness = Harness(on_rejected=None)

    harness.deliver(b"hello")
    harness.deliver(controller_input())

    assert TOPIC in capsys.readouterr().out
    assert len(harness.received) == 1


# Errors in the caller's functions


def fail(*args):
    raise RuntimeError("caller's mistake")


def test_error_in_message_function_is_logged_and_the_next_still_arrives(capsys):
    received = []

    def fail_on_the_first(topic, message):
        received.append(message["seq"])
        if len(received) == 1:
            fail()

    harness = Harness(on_message=fail_on_the_first)
    harness.deliver(controller_input(seq=1))
    harness.deliver(controller_input(seq=2))

    assert received == [1, 2]
    assert "caller's mistake" in capsys.readouterr().out
    # The message was fine, so it isn't reported as a bad one.
    assert harness.rejected == []


def exit_on_the_first(received):
    def on_message(topic, message):
        received.append(message["seq"])
        if len(received) == 1:
            sys.exit(1)

    return on_message


def test_exit_in_message_function_is_logged_and_the_next_still_arrives(capsys):
    """The spec says any error. sys.exit() raises SystemExit, not an Exception."""
    received = []
    harness = Harness(on_message=exit_on_the_first(received))

    harness.deliver(controller_input(seq=1))
    harness.deliver(controller_input(seq=2))

    assert received == [1, 2]
    assert "SystemExit" in capsys.readouterr().out


def test_errors_in_the_other_functions_are_logged_too(capsys, monkeypatch):
    harness = Harness(on_connect=fail, on_disconnect=fail, on_rejected=fail)
    asked_for = []
    monkeypatch.setattr(
        harness.client, "subscribe", lambda topic, *args, **kw: asked_for.append(topic)
    )

    harness.connect()
    harness.deliver(b"hello")
    harness.lose_connection()
    harness.deliver(controller_input())

    assert asked_for == [TOPIC]
    assert capsys.readouterr().out.count("RuntimeError: caller's mistake") == 3
    assert len(harness.received) == 1


# Connecting


def test_connecting_twice_subscribes_twice(harness, subscriptions):
    harness.connect()
    harness.lose_connection()
    harness.connect()

    assert subscriptions == [TOPIC, TOPIC]
    assert harness.events == ["connect", "disconnect", "connect"]


def test_connected_follows_the_connection(harness, subscriptions):
    assert harness.subscriber.connected is False
    harness.connect()
    assert harness.subscriber.connected is True
    harness.lose_connection()
    assert harness.subscriber.connected is False


def test_refused_connection_is_not_reported_as_a_connect(
    harness, subscriptions, capsys
):
    harness.connect(reason="Not authorized")
    harness.lose_connection()

    assert subscriptions == []
    assert harness.events == []
    assert harness.subscriber.connected is False
    assert "Not authorized" in capsys.readouterr().out


def test_every_topic_is_subscribed_to(monkeypatch):
    harness = Harness(topics=[TOPIC, "hydrobotics/rov/+/telemetry"])
    asked_for = []
    monkeypatch.setattr(
        harness.client, "subscribe", lambda topic, *args, **kw: asked_for.append(topic)
    )

    harness.connect()

    assert asked_for == [TOPIC, "hydrobotics/rov/+/telemetry"]


# Starting and stopping


@pytest.fixture
def closed_port():
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@pytest.fixture
def silent_server():
    """Accepts connections and never says anything, like a hung broker."""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        s.listen()
        yield s.getsockname()[1]


def test_start_returns_at_once_when_the_broker_is_down(closed_port):
    harness = Harness(broker_port=closed_port)

    started = time.monotonic()
    harness.subscriber.start()
    took = time.monotonic() - started
    harness.subscriber.stop()

    assert took < 0.5
    assert harness.events == []


def test_the_reason_for_not_connecting_is_logged_once(closed_port, capsys):
    harness = Harness(broker_port=closed_port)
    for _ in range(3):
        try:
            raise ConnectionRefusedError("nobody there")
        except OSError:  # where paho calls it from
            harness.client.on_connect_fail(harness.client, None)

    assert capsys.readouterr().out.count("nobody there") == 1


@pytest.mark.parametrize("use_tls", [False, True])
def test_stop_is_quick_when_the_broker_never_answers(silent_server, use_tls):
    """The Input Processor has 2 s to exit in."""
    harness = Harness(broker_port=silent_server, use_tls=use_tls, tls_insecure=True)
    harness.subscriber.start()
    time.sleep(0.3)

    started = time.monotonic()
    harness.subscriber.stop()

    assert time.monotonic() - started < 1.5


def test_nothing_is_passed_on_after_stop(harness, subscriptions):
    harness.connect()
    harness.subscriber.stop()
    harness.deliver(controller_input())
    harness.lose_connection()
    harness.connect()

    assert harness.received == []
    assert harness.events == ["connect"]
    assert harness.subscriber.connected is False


def test_stop_without_start_does_nothing(harness):
    harness.subscriber.stop()


def test_username_is_optional():
    Harness()
    Harness(username="pilot", password="secret")


def test_loading_schemas_is_logged_through_the_callers_function(capsys):
    """Printing can block, and a new subscriber may be made while driving."""
    logged = []
    capsys.readouterr()

    Harness(log=logged.append)

    assert capsys.readouterr().out == ""
    assert any("Loading schemas" in text for text in logged)


def test_schemas_that_fail_to_load_are_logged_through_the_callers_function(
    capsys, monkeypatch
):
    def unreadable(path):
        raise OSError("disk gone")

    monkeypatch.setattr("common.mqtt.schema_loader._load_json", unreadable)
    logged = []
    capsys.readouterr()

    with pytest.raises(ValueError):
        Harness(log=logged.append)

    assert capsys.readouterr().out == ""
    assert any("disk gone" in text for text in logged)


def test_unloadable_schemas_are_an_error(monkeypatch):
    monkeypatch.setattr(
        "common.mqtt.subscriber.load_schemas", lambda *args, **kwargs: None
    )
    with pytest.raises(ValueError):
        Harness()


# Logging happens on paho's thread too, so it must never raise either


class Cp936Output(io.TextIOWrapper):
    """Output sent to a file on a Chinese-language Windows, as run-all.py does."""

    def __init__(self):
        super().__init__(io.BytesIO(), encoding="cp936")

    def text(self) -> str:
        self.flush()
        return self.buffer.getvalue().decode("cp936")


class BrokenOutput:
    encoding = "utf-8"

    def write(self, text):
        raise OSError("the terminal is gone")

    def flush(self):
        raise OSError("the terminal is gone")


@pytest.mark.parametrize("character", ["\ud800", "\U0001f600"])
def test_text_the_output_cannot_show_does_not_stop_receiving(monkeypatch, character):
    def fail_with_the_session(topic, message):
        raise RuntimeError(f"session {message['session_id']} 拒绝")

    harness = Harness(on_message=fail_with_the_session, on_rejected=None)
    output = Cp936Output()
    monkeypatch.setattr("sys.stdout", output)

    harness.deliver(controller_input(session_id=character))
    harness.deliver(controller_input(source=character))

    # Escaped where it has to be, readable where it can be.
    assert "RuntimeError: session \\" in output.text()
    assert "拒绝" in output.text()
    assert "Ignored message" in output.text()


def test_everything_is_logged_through_the_callers_function(capsys):
    logged = []
    harness = Harness(log=logged.append, on_message=fail, on_rejected=None)
    capsys.readouterr()
    logged.clear()  # loading the schemas

    harness.connect(reason="Not authorized")
    harness.client.on_connect_fail(harness.client, None)
    harness.deliver(b"hello")
    harness.deliver(controller_input())

    assert len(logged) == 4
    assert "caller's mistake" in logged[3]
    assert capsys.readouterr().out == ""


def test_error_in_the_log_function_does_not_stop_receiving():
    harness = Harness(log=fail, on_rejected=None)

    harness.deliver(b"hello")
    harness.connect(reason="Not authorized")
    harness.deliver(controller_input())

    assert len(harness.received) == 1


def test_broken_output_does_not_stop_receiving(monkeypatch):
    harness = Harness(on_rejected=None)
    monkeypatch.setattr("sys.stdout", BrokenOutput())

    harness.deliver(b"hello")
    harness.connect(reason="Not authorized")
    harness.client.on_connect_fail(harness.client, None)
    harness.deliver(controller_input())

    assert len(harness.received) == 1


def test_error_while_subscribing_is_logged(capsys):
    harness = Harness(topics=["not/#/valid", TOPIC])

    harness.connect()

    assert "Invalid subscription filter" in capsys.readouterr().out
    assert harness.events == ["connect"]
