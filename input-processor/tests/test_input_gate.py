"""Which messages count, the 500 ms rule, and logging ignored messages."""

import json

import pytest
from conftest import controller_input
from input_gate import (
    ANOTHER_SESSION,
    NOT_NEWER,
    TEST_INPUT,
    IgnoredLog,
    InputGate,
)
from paho.mqtt.client import MQTTMessage

from common.mqtt.subscriber import NOT_JSON, SCHEMA_MISMATCH, MQTTSubscriber

TOPIC = "rov/controller/input"


class Gate:
    """An InputGate, its clock, and what it logs."""

    def __init__(self, clock, allow_test_input=False):
        self.clock = clock
        self.lines = []
        self.ignored = IgnoredLog(self.lines.append, clock)
        self.gate = InputGate(allow_test_input, self.ignored, clock)

    def offer(self, **changes):
        self.gate.offer(TOPIC, controller_input(**changes))

    def driving(self):
        reading = self.gate.reading()
        return None if reading is None else reading.session_id

    def axes(self):
        return self.gate.reading().axes


@pytest.fixture
def g(clock):
    return Gate(clock)


def test_nothing_before_any_input(g):
    assert g.gate.reading() is None


def test_an_accepted_message_is_the_reading(g):
    g.offer(axes=[0.5, 0, 0, 0])
    reading = g.gate.reading()
    assert reading.session_id == "k3f9a2"
    assert reading.axes == [0.5, 0, 0, 0]
    assert reading.buttons == [0] * 17


def test_the_latest_reading_replaces_the_others(g):
    for seq in range(1, 11):
        g.offer(seq=seq, axes=[seq / 10, 0, 0, 0])
    assert g.axes() == [1.0, 0, 0, 0]


def test_at_499_ms_the_reading_is_still_there_at_500_it_is_gone(g):
    g.offer()
    g.clock.advance(0.499)
    assert g.driving() == "k3f9a2"
    g.clock.advance(0.001)
    assert g.gate.reading() is None


def test_fresh_input_resumes_at_once(g):
    g.offer(seq=1)
    g.clock.advance(2)
    assert g.gate.reading() is None
    g.offer(seq=2, axes=[0.3, 0, 0, 0])
    assert g.axes() == [0.3, 0, 0, 0]


def test_test_input_is_refused_by_default(g):
    g.offer(source="fake")
    assert g.gate.reading() is None
    assert g.lines == [f"Ignored a message: {TEST_INPUT}"]


def test_test_input_is_accepted_when_allowed(clock):
    g = Gate(clock, allow_test_input=True)
    g.offer(source="fake")
    assert g.driving() == "k3f9a2"


@pytest.mark.parametrize("seq", [5, 4, 0])
def test_a_repeated_or_lower_seq_is_ignored(g, seq):
    g.offer(seq=5, axes=[0.5, 0, 0, 0])
    g.offer(seq=seq, axes=[0.9, 0, 0, 0])
    assert g.axes() == [0.5, 0, 0, 0]
    assert g.lines == [f"Ignored a message: {NOT_NEWER}"]


def test_seq_as_a_float_counts(g):
    g.offer(seq=1.0)
    g.offer(seq=2.0, axes=[0.2, 0, 0, 0])
    g.offer(seq=2, axes=[0.9, 0, 0, 0])
    assert g.axes() == [0.2, 0, 0, 0]


def test_another_session_is_ignored_while_one_drives(g):
    g.offer(session_id="first", seq=10)
    g.clock.advance(0.3)
    g.offer(session_id="second", seq=1, axes=[0.9, 0, 0, 0])
    assert g.driving() == "first"
    assert g.lines == [f"Ignored a message: {ANOTHER_SESSION}"]


def test_another_session_drives_once_the_first_is_silent_for_500_ms(g):
    g.offer(session_id="first", seq=10)
    g.clock.advance(0.5)
    g.offer(session_id="second", seq=1)
    assert g.driving() == "second"
    # Now the first is the other session.
    g.offer(session_id="first", seq=11)
    assert g.driving() == "second"


def test_a_reloaded_page_is_accepted(g):
    """A reload makes a new session, whose seq starts again at 0."""
    g.offer(session_id="before", seq=4821)
    g.clock.advance(0.6)
    g.offer(session_id="after", seq=0)
    assert g.driving() == "after"


def test_the_same_session_returning_needs_a_higher_seq(g):
    g.offer(session_id="first", seq=10)
    g.clock.advance(1)
    g.offer(session_id="first", seq=3)
    assert g.gate.reading() is None


def ignored_kinds(g):
    """One of each kind of ignored message."""
    g.offer(source="fake", seq=100)
    g.offer(seq=1)  # repeated
    g.offer(seq=0)  # lower
    g.offer(session_id="someone else", seq=100)
    g.gate.rejected(TOPIC, NOT_JSON, "Expecting value")


def test_ignored_messages_dont_reset_the_timer(g):
    g.offer(seq=1)
    g.clock.advance(0.4)
    ignored_kinds(g)
    g.clock.advance(0.1)
    assert g.gate.reading() is None


def test_ignored_messages_are_logged_once_every_5_s_per_reason_with_a_count(g):
    g.offer(seq=1)
    for _ in range(3):
        g.offer(seq=1)
    g.gate.rejected(TOPIC, NOT_JSON, "first")
    g.gate.rejected(TOPIC, NOT_JSON, "second")
    assert g.lines == [
        f"Ignored a message: {NOT_NEWER}",
        f"Ignored a message: {NOT_JSON} (first)",
    ]

    g.clock.advance(4.9)
    g.ignored.flush()
    assert len(g.lines) == 2

    g.clock.advance(0.1)
    g.ignored.flush()
    assert g.lines[2:] == [
        f"Ignored 2 messages in the last 5 s: {NOT_NEWER}",
        f"Ignored a message: {NOT_JSON} (second)",
    ]

    g.clock.advance(10)
    g.ignored.flush()
    assert len(g.lines) == 4  # nothing waiting


def test_a_reason_ignored_again_after_5_s_is_logged_at_once(g):
    g.offer(source="fake")
    g.clock.advance(6)
    g.offer(source="fake")
    assert g.lines == [f"Ignored a message: {TEST_INPUT}"] * 2


def deliver(subscriber, payload: bytes):
    message = MQTTMessage(topic=TOPIC.encode())
    message.payload = payload
    subscriber.client.on_message(subscriber.client, None, message)


def test_the_subscribers_rejections_are_counted_too(g):
    subscriber = MQTTSubscriber(
        "127.0.0.1",
        1883,
        "test",
        [TOPIC],
        on_message=g.gate.offer,
        on_rejected=g.gate.rejected,
        log=lambda line: None,
    )
    deliver(subscriber, json.dumps(controller_input(seq=1)).encode())
    for _ in range(3):
        deliver(subscriber, b"not json")
        deliver(
            subscriber, json.dumps(controller_input(seq=2, axes=[2, 0, 0, 0])).encode()
        )
    assert g.driving() == "k3f9a2"
    assert [line.split(":")[0] for line in g.lines] == ["Ignored a message"] * 2
    assert NOT_JSON in g.lines[0] and SCHEMA_MISMATCH in g.lines[1]

    g.clock.advance(0.4)
    g.clock.advance(0.1)
    assert g.gate.reading() is None  # rejections didn't reset the timer

    g.clock.advance(5)
    g.ignored.flush()
    assert any(line.startswith("Ignored 2 messages") for line in g.lines[2:])
