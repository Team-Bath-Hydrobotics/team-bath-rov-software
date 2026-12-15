import json
import math
import sys
import threading
import traceback
from collections.abc import Callable, Iterable

import paho.mqtt.client as mqtt
from jsonschema.validators import validator_for

from .schema_loader import get_schema_for_topic, load_schemas

# Why a message was rejected. Fixed texts, so that callers can count each kind.
NOT_JSON = "not valid JSON"
NO_SCHEMA = "no schema for this topic"
SCHEMA_MISMATCH = "doesn't match the schema"
RETAINED = "retained by the broker, so it may be old"
TOO_BIG = "too big"

# How long to wait, in seconds, for a broker that has gone quiet to answer a ping.
KEEPALIVE_S = 10

# Waits between attempts to connect. After a drop: 1, 2, 4, 8, then 10 s each. If the
# broker is down at the start, paho takes the first two together: 3, 4, 8, then 10 s.
RECONNECT_MIN_S = 1
RECONNECT_MAX_S = 10

# The longest stop() waits for paho's thread, which can be busy connecting.
STOP_TIMEOUT_S = 1

# Checking a long list takes about 2.5 s per megabyte, and nothing is received meanwhile.
MAX_PAYLOAD_BYTES = 10_000

MAX_DETAIL_LENGTH = 300

# What is caught from the caller's functions. SystemExit too, from sys.exit(): it
# isn't an Exception, but it would still end paho's thread, and all receiving.
CAUGHT = (Exception, SystemExit)


class MQTTSubscriber:
    """Receives JSON messages and passes on the ones that match their topic's schema.

    The functions given to it are called on paho's network thread. While one runs
    nothing else is received, so they must be quick. An error in one is logged, and
    receiving carries on. Nothing limits how often that is logged.

    A subscriber can be started once. Make a new one to start again.
    """

    def __init__(
        self,
        broker_host: str,
        broker_port: int,
        client_id: str,
        topics: Iterable[str],
        on_message: Callable[[str, dict], None],
        on_connect: Callable[[], None] | None = None,
        on_disconnect: Callable[[str], None] | None = None,
        on_rejected: Callable[[str, str, str], None] | None = None,
        use_tls: bool = False,
        tls_insecure: bool = False,
        tls_ca_certs: str | None = None,
        username: str | None = None,
        password: str | None = None,
        max_payload_bytes: int = MAX_PAYLOAD_BYTES,
        log: Callable[[str], None] | None = None,
    ):
        """Sets up the subscriber. Nothing connects until start().

        on_message(topic, message): a message that matches its schema.
        on_connect(): connected, at the start or again after a drop.
        on_disconnect(reason): the connection was lost. Not called by stop().
        on_rejected(topic, reason, detail): a message that was ignored. The reason is
            one of the constants at the top of this file. Logged if not supplied.
        log(text): replaces printing, which can block, and so stop receiving, when
            nothing is reading the output.
        """
        self._log_function = log or _print
        schemas = load_schemas(log=self._log)
        if not schemas:
            raise ValueError("Failed to start subscriber: Could not load schemas.")
        # Built once: building one for every message is over ten times slower.
        self._validators = {
            pattern: validator_for(schema)(schema)
            for pattern, schema in schemas.items()
        }

        self.broker_host = broker_host
        self.broker_port = broker_port
        self.topics = list(topics)
        self.max_payload_bytes = max_payload_bytes
        self._connected = False
        self._receiving_thread = None
        self._stopped = False
        self._last_connect_error = None
        self._message_function = on_message
        self._connect_function = on_connect
        self._disconnect_function = on_disconnect
        self._rejected_function = on_rejected or self._log_rejected

        self.client = mqtt.Client(
            callback_api_version=mqtt.CallbackAPIVersion.VERSION2,
            client_id=client_id,
        )
        if username is not None:
            self.client.username_pw_set(username=username, password=password)
        if use_tls:
            self.client.tls_set(ca_certs=tls_ca_certs)
            self.client.tls_insecure_set(tls_insecure)
        self.client.reconnect_delay_set(
            min_delay=RECONNECT_MIN_S, max_delay=RECONNECT_MAX_S
        )
        self.client.on_connect = self._on_connect
        self.client.on_connect_fail = self._on_connect_fail
        self.client.on_disconnect = self._on_disconnect
        self.client.on_message = self._on_message

    @property
    def connected(self) -> bool:
        """Whether messages can arrive now.

        Also False if paho's thread has died. That isn't reported any other way, and
        only a new subscriber recovers from it.
        """
        return self._connected and self._receiving_thread.is_alive()

    def start(self):
        """Starts receiving in the background, and keeps trying if the broker is down."""
        self.client.connect_async(
            self.broker_host, self.broker_port, keepalive=KEEPALIVE_S
        )
        self.client.loop_start()

    def stop(self):
        """Disconnects. Takes STOP_TIMEOUT_S at most, whatever the broker is doing."""
        self._stopped = True
        self._connected = False
        self.client.disconnect()
        # loop_stop() waits for paho's thread with no limit, and that thread can be
        # in the middle of connecting. It is a daemon, so it can be left behind.
        stopping = threading.Thread(target=self.client.loop_stop, daemon=True)
        stopping.start()
        stopping.join(STOP_TIMEOUT_S)

    # Called by paho, on its thread. An exception here would end that thread, and
    # with it all receiving, without any sign of it.

    def _on_connect(self, client, userdata, flags, reason_code, properties):
        if self._stopped:
            return
        if reason_code.is_failure:
            self._log(f"MQTT broker refused the connection: {reason_code}")
            return
        self._receiving_thread = threading.current_thread()
        self._connected = True
        self._last_connect_error = None
        # The broker forgets subscriptions when the connection drops.
        for topic in self.topics:
            self._call(client.subscribe, topic)
        self._call(self._connect_function)

    def _on_connect_fail(self, client, userdata):
        # paho doesn't pass the error on, but calls this while handling it.
        error = str(sys.exc_info()[1])
        if self._stopped or error == self._last_connect_error:
            return
        self._last_connect_error = error
        self._log(
            f"Can't connect to MQTT broker at {self.broker_host}:{self.broker_port}, "
            f"still trying: {error}"
        )

    def _on_disconnect(self, client, userdata, flags, reason_code, properties):
        # paho also calls this when a connection was never accepted.
        if self._stopped or not self._connected:
            return
        self._connected = False
        self._call(self._disconnect_function, str(reason_code))

    def _on_message(self, client, userdata, msg):
        if self._stopped:
            return
        try:
            topic = msg.topic
            message, reason, detail = self._read(topic, msg)
        except CAUGHT:
            self._log(f"Failed to read an MQTT message:\n{traceback.format_exc()}")
            return
        if reason:
            self._call(self._rejected_function, topic, reason, detail)
        else:
            self._call(self._message_function, topic, message)

    def _read(self, topic: str, msg: mqtt.MQTTMessage):
        """Returns (message, None, None), or (None, reason, detail) if it is bad."""
        # The broker replays a retained message at every connect, however old it is.
        if msg.retain:
            return None, RETAINED, ""
        if len(msg.payload) > self.max_payload_bytes:
            return None, TOO_BIG, f"{len(msg.payload)} bytes"
        validator = get_schema_for_topic(self._validators, topic)
        if validator is None:
            return None, NO_SCHEMA, ""
        try:
            message = json.loads(
                msg.payload, parse_constant=_reject_constant, parse_float=_finite_float
            )
        except (ValueError, RecursionError) as e:
            return None, NOT_JSON, str(e)[:MAX_DETAIL_LENGTH]
        error = next(validator.iter_errors(message), None)
        if error is not None:
            detail = f"{error.json_path}: {error.message}"
            return None, SCHEMA_MISMATCH, detail[:MAX_DETAIL_LENGTH]
        return message, None, None

    def _call(self, function, *args):
        """Calls one of the caller's functions, logging any error it raises."""
        if function is None:
            return
        try:
            function(*args)
        except CAUGHT:
            self._log(
                "Error in a function called by the MQTT subscriber:\n"
                + traceback.format_exc()
            )

    def _log_rejected(self, topic: str, reason: str, detail: str):
        self._log(f"Ignored message on topic {topic}: {reason}. {detail}")

    def _log(self, text: str):
        """Logs, without ever raising: an error here would end all receiving."""
        try:
            self._log_function(text)
        except CAUGHT:
            pass


# JSON has no NaN or infinity, but Python reads them, and they pass a schema's checks.


def _reject_constant(name: str):
    raise ValueError(f"{name} is not allowed")


def _finite_float(text: str) -> float:
    value = float(text)
    if not math.isfinite(value):
        raise ValueError(f"{text} is too big")
    return value


def _print(text: str):
    """Prints, escaping what the output can't show, such as an emoji on Windows when
    output goes to a file."""
    encoding = sys.stdout.encoding or "utf-8"
    print(text.encode(encoding, "backslashreplace").decode(encoding))
