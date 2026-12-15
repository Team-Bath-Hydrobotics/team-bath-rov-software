"""Input Processor: Controller Input from the web app, to the Pi, every 20 ms.

    uv run python src/input_processor.py --config src/config.json

Subscribes to rov/controller/input and sends the Pi's code the 14-value packet it
reads. Whenever no input has been accepted for 0.5 s, it sends neutral.
"""

import argparse
import json
import os
import signal
import sys
import threading
import time
import traceback
import uuid
from dataclasses import dataclass

import output
from converting import NEUTRAL_PACKET, NEUTRAL_VALUES, pack, to_pi_values
from dotenv import load_dotenv
from input_gate import STOP_AFTER_S, IgnoredLog, InputGate
from pi_link import PiLink

from common.mqtt.subscriber import MQTTSubscriber

TOPIC = "rov/controller/input"

# One packet to the Pi this often, on its own clock.
PERIOD_S = 0.020

# The longest a logged line from a message can be.
MAX_LOGGED = 400


@dataclass
class Settings:
    broker_host: str = "localhost"
    broker_port: int = 8883
    use_tls: bool = True
    tls_ca_certs: str | None = "../mqtt/mkcert-rootCA.pem"
    pi_host: str = "10.0.0.1"
    pi_port: int = 5005
    allow_test_input: bool = False


def load_settings(config_path: str) -> Settings:
    """Reads the config file, then the overrides in .env next to it, or in the
    environment."""
    load_dotenv(dotenv_path=os.path.join(os.path.dirname(config_path), ".env"))
    with open(config_path, encoding="utf-8") as f:
        config = json.load(f)
    mqtt = config.get("mqtt", {})
    pi = config.get("pi", {})
    defaults = Settings()

    use_tls = os.getenv("MQTT_USE_TLS")
    if use_tls is None:
        use_tls = _true_or_false(mqtt, "use_tls", defaults.use_tls)
    else:
        use_tls = use_tls.strip().lower() in {"1", "true", "yes", "on"}

    return Settings(
        broker_host=os.getenv("MQTT_BROKER_HOST")
        or mqtt.get("broker_host", defaults.broker_host),
        broker_port=int(
            os.getenv("MQTT_BROKER_PORT")
            or mqtt.get("broker_port", defaults.broker_port)
        ),
        use_tls=use_tls,
        tls_ca_certs=os.getenv("MQTT_TLS_CA_CERTS")
        or mqtt.get("tls_ca_certs", defaults.tls_ca_certs),
        pi_host=pi.get("host", defaults.pi_host),
        pi_port=int(pi.get("port", defaults.pi_port)),
        allow_test_input=_true_or_false(
            config, "allow_test_input", defaults.allow_test_input
        ),
    )


def _true_or_false(section: dict, name: str, default: bool) -> bool:
    """A setting that must be JSON true or false. A string such as "false" would
    otherwise count as true, and allow test input to drive the ROV."""
    value = section.get(name, default)
    if not isinstance(value, bool):
        raise ValueError(f"Setting {name} must be true or false, not {value!r}")
    return value


class Sender:
    """The sending loop: every PERIOD_S, the latest reading or neutral, to the Pi."""

    def __init__(
        self,
        gate: InputGate,
        pi: PiLink,
        logs: tuple = (),
        clock=time.monotonic,
        sleep=time.sleep,
        status: output.StatusLine | None = None,
    ):
        self._gate = gate
        self._pi = pi
        self._logs = logs  # IgnoredLogs, flushed so waiting counts get logged
        self._status = status
        self._clock = clock
        self._sleep = sleep
        self._session = _NOT_YET
        self._neutral_shown = False

    def run(self, stop: threading.Event):
        """Sends until stop is set. Skips ahead, rather than sending extra packets,
        if it falls more than one period behind."""
        deadline = self._clock()
        while not stop.is_set():
            self.tick()
            deadline += PERIOD_S
            now = self._clock()
            if now - deadline > PERIOD_S:
                deadline = now
            if deadline > now:
                self._sleep(deadline - now)

    def tick(self):
        """Sends one packet."""
        reading = self._gate.reading()
        if reading is None:
            values, packet = NEUTRAL_VALUES, NEUTRAL_PACKET
        else:
            values = to_pi_values(reading.axes, reading.buttons)
            packet = pack(values)
        # Sent before anything is printed: printing can block, and the reading
        # mustn't go stale between being read and being sent.
        sent = self._pi.send(packet)
        self._show_state(reading)
        if sent and (reading is not None or not self._neutral_shown):
            output.packet(values)
            self._neutral_shown = reading is None
        for log in self._logs:
            log.flush()
        if self._status is not None:
            self._status.tick()

    def state(self) -> str:
        """What the status line says it is doing."""
        if self._session is _NOT_YET or self._session is None:
            return "sending neutral"
        return f"driving, session {output.shown(self._session)}"

    def _show_state(self, reading):
        session = None if reading is None else reading.session_id
        if session == self._session:
            return
        if session is not None:
            output.state_change(f"Driving: session {output.shown(session)}")
        elif self._session is _NOT_YET:
            output.state_change("No Controller Input yet: sending neutral")
        else:
            output.state_change(
                f"Stopped: no input accepted for {STOP_AFTER_S} s, sending neutral"
            )
        self._session = session
        self._neutral_shown = False


_NOT_YET = object()


def run(settings: Settings, stop: threading.Event | None = None) -> int:
    """Runs until Ctrl+C, a stop request, or an error. Returns the exit code."""
    stop = stop or threading.Event()
    if settings.allow_test_input:
        output.state_change(
            'Test input allowed: messages from source "fake" drive. '
            "Never use these settings with the ROV in the water."
        )
    ignored = IgnoredLog(
        lambda line: output.state_change(output.shown(line, MAX_LOGGED))
    )
    # The subscriber logs an error in on_message for every message: limit repeats.
    subscriber_log = IgnoredLog(
        output.state_change, once="", many="{count} times in {seconds:.0f} s: "
    )
    gate = InputGate(settings.allow_test_input, ignored)
    received = output.StatusLine(
        broker=lambda: "connected" if subscriber.connected else "not connected",
        pi=lambda: "connected" if pi.connected else "not connected",
        state=lambda: sender.state(),
    )
    subscriber = MQTTSubscriber(
        broker_host=settings.broker_host,
        broker_port=settings.broker_port,
        client_id=f"input-processor-{uuid.uuid4().hex[:8]}",
        topics=[TOPIC],
        on_message=lambda topic, message: (
            received.count(),
            gate.offer(topic, message),
        ),
        on_connect=lambda: output.state_change("Broker connected"),
        on_disconnect=lambda reason: output.state_change(
            f"Broker disconnected ({reason}), retrying"
        ),
        on_rejected=lambda *args: (received.count(), gate.rejected(*args)),
        use_tls=settings.use_tls,
        tls_ca_certs=settings.tls_ca_certs if settings.use_tls else None,
        log=subscriber_log.add,
    )
    pi = PiLink(
        settings.pi_host,
        settings.pi_port,
        log=output.state_change,
        on_fatal=stop.set,  # the port was taken after starting: nothing more to do
    )
    sender = Sender(gate, pi, logs=(ignored, subscriber_log), status=received)
    try:
        pi.start()
    except OSError as error:
        output.state_change(
            f"Can't listen for the Pi on {settings.pi_host}:{settings.pi_port}: {error}"
        )
        return 1

    output.state_change(
        f"Waiting for the broker at {settings.broker_host}:{settings.broker_port}"
    )
    subscriber.start()
    code, why = 0, "asked to stop"
    try:
        sender.run(stop)
        if pi.failure is not None:
            code, why = 1, f"can't listen for the Pi: {pi.failure}"
    except KeyboardInterrupt as stopped:
        why = getattr(stopped, "why", "Ctrl+C")
    except BaseException:
        code, why = 1, "error in the sending loop:\n" + traceback.format_exc()
    finally:
        # Neutral first, before printing, which can block, and before stopping the
        # subscriber, which can take a second.
        pi.close(last_packet=NEUTRAL_PACKET)
        output.state_change(f"Stopping: {why}")
        subscriber.stop()
    output.state_change("Stopped: sent neutral and closed the Pi's connection")
    return code


class _Signalled(KeyboardInterrupt):
    """Stops like Ctrl+C, saying which signal did it."""

    def __init__(self, signum):
        super().__init__()
        self.why = signal.Signals(signum).name


def _stop_on_signal(signum, frame):
    raise _Signalled(signum)


def main() -> int:
    parser = argparse.ArgumentParser(description="ROV Input Processor")
    parser.add_argument(
        "--config", required=True, help="Path to the JSON configuration file"
    )
    args = parser.parse_args()
    for name in ("SIGTERM", "SIGBREAK"):
        if hasattr(signal, name):
            signal.signal(getattr(signal, name), _stop_on_signal)
    try:
        settings = load_settings(args.config)
    except (OSError, ValueError) as error:
        output.state_change(f"Can't read the settings in {args.config}: {error}")
        output.close()
        return 1
    try:
        return run(settings)
    finally:
        output.close()  # prints what is waiting, for at most 1 s


if __name__ == "__main__":
    sys.exit(main())
