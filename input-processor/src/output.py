"""Everything the Input Processor prints. One function per kind of line.

Lines are handed to a separate thread, so that a terminal that has stopped reading
(on Windows, selecting text pauses output) can't hold up the sending loop. If it
falls behind, packet lines are dropped. State changes and status lines never are.
"""

import sys
import threading
import time
from collections import deque

from converting import NAMES

# The longest session id shown. The web app's are a few characters.
MAX_SHOWN = 40

# Packet lines waiting to be printed, at most: 2 s of them at 50 a second. Beyond
# this they are dropped.
MAX_WAITING_PACKETS = 100

# The longest the exit waits for waiting lines to be printed.
EXIT_WAIT_S = 1.0

_STATE = "state"
_PACKET = "packet"


class Printer:
    """Prints lines on its own thread, in the order they were handed over."""

    def __init__(self, write=None, max_packets: int = MAX_WAITING_PACKETS):
        self._write = write or (lambda text: _print(text))
        self._max_packets = max_packets
        self._lines = deque()  # (kind, text)
        self._packets = 0  # packet lines in _lines
        self._writing = False
        self._closed = False
        self._thread = None
        self._cond = threading.Condition()

    def add(self, text: str, kind: str = _STATE):
        """Queues a line. Never blocks. A packet line is dropped if too many wait."""
        with self._cond:
            if self._closed:
                direct = True
            else:
                direct = False
                if kind == _PACKET:
                    if self._packets >= self._max_packets:
                        return
                    self._packets += 1
                self._lines.append((kind, text))
                self._start_thread()
                self._cond.notify_all()
        if direct:
            self._write(text)

    def flush(self, timeout: float = 2.0) -> bool:
        """Waits until everything queued is printed. Returns False if it timed out."""
        deadline = time.monotonic() + timeout
        with self._cond:
            while self._lines or self._writing:
                left = deadline - time.monotonic()
                if left <= 0:
                    return False
                self._cond.wait(left)
        return True

    def close(self, timeout: float = EXIT_WAIT_S):
        """Prints what is waiting, but waits at most timeout for it. After this,
        lines are printed directly."""
        done = self.flush(timeout)
        with self._cond:
            self._closed = True
            self._cond.notify_all()
            thread = self._thread
        if done and thread is not None:
            thread.join(0.2)

    def _start_thread(self):
        # Called with the lock held.
        if self._thread is None or not self._thread.is_alive():
            self._thread = threading.Thread(
                target=self._run, name="output", daemon=True
            )
            self._thread.start()

    def _run(self):
        while True:
            with self._cond:
                while not self._lines:
                    if self._closed:
                        return
                    self._cond.wait()
                kind, text = self._lines.popleft()
                if kind == _PACKET:
                    self._packets -= 1
                self._writing = True
            try:
                self._write(text)
            except Exception:
                pass
            finally:
                with self._cond:
                    self._writing = False
                    self._cond.notify_all()


_printer = Printer()


def flush(timeout: float = 2.0) -> bool:
    """Waits until the lines handed over so far are printed. For tests."""
    return _printer.flush(timeout)


def close():
    """Called at exit: prints what is waiting, for at most one second."""
    _printer.close()


def state_change(text: str):
    """A line for a change of state, an ignored message, or an error. Never dropped."""
    _printer.add(f"{_now()}  {text}")


def status(broker: str, pi: str, state: str, messages_per_second: float):
    """The line printed every 10 s. Never dropped."""
    _printer.add(
        f"{_now()}  STATUS  broker {broker}, Pi {pi}, {state}, "
        f"{messages_per_second:.1f} messages/s"
    )


def packet(values: tuple):
    """One line for a packet sent to the Pi, its 14 values named. Dropped if the
    printing is behind."""
    _printer.add(f"{_now()}  TO PI  {format_packet(values)}", _PACKET)


class StatusLine:
    """Prints the status line every `every` seconds, with the rate of messages
    received since the last one. The sending loop calls tick(); the clock is passed
    in so that tests needn't wait."""

    def __init__(self, broker, pi, state, clock=time.monotonic, every: float = 10.0):
        """broker, pi and state are functions that give the text to show."""
        self._broker = broker
        self._pi = pi
        self._state = state
        self._clock = clock
        self._every = every
        self._lock = threading.Lock()
        self._count = 0
        self._since = clock()

    def count(self):
        """A message arrived. Safe to call from any thread."""
        with self._lock:
            self._count += 1

    def tick(self):
        now = self._clock()
        with self._lock:
            elapsed = now - self._since
            if elapsed < self._every:
                return
            rate = self._count / elapsed
            self._count = 0
            self._since = now
        status(self._broker(), self._pi(), self._state(), rate)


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
