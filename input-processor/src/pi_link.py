"""The Pi's connection: listening for it, and sending it packets.

The Pi connects to the laptop, so the Input Processor listens. The sending loop only
calls send(), which never blocks and never raises for a connection problem.

The broker, the Pi and the cable can come and go in any order:

- If the address doesn't exist yet (no cable), the listener is retried, with waits of
  1, 2, 4, 8, then 10 s each. A listener that breaks later is started again the same
  way.
- If the port is taken, that is reported and not retried: start() raises
  PortTakenError, or, if it happens later, `failure` is set and on_fatal is called.
- A new connection replaces the old one, whose unsent packets are dropped. A Pi
  that was unplugged looks connected to the laptop, so the newest one must win.
"""

import errno
import os
import socket
import threading

# The Pi's packets are 64 bytes. A small send buffer means few packets wait in it, so
# little old input arrives after a stalled link recovers.
SEND_BUFFER_BYTES = 512

# How often the listening thread checks whether it should stop.
ACCEPT_POLL_S = 0.2

# How long close() may spend sending the last packet.
LAST_SEND_TIMEOUT_S = 0.3

# Waits between attempts to listen: 1, 2, 4, 8, then 10 s each, as the subscriber's.
LISTEN_RETRY_WAITS_S = (1, 2, 4, 8, 10)

# Windows has its own numbers for these, which Python also reports as errno on it.
_PORT_TAKEN = {errno.EADDRINUSE, errno.EACCES, 10048, 10013}


class PortTakenError(OSError):
    """Something else is listening on the port."""


def _listen_waits():
    """The waits between attempts: 1, 2, 4, 8, then 10 s for ever."""
    yield from LISTEN_RETRY_WAITS_S
    while True:
        yield LISTEN_RETRY_WAITS_S[-1]


class PiLink:
    """Listens for the Pi, and sends it packets without ever blocking."""

    def __init__(self, host: str, port: int, log, wait=None, on_fatal=None):
        """wait(seconds) is how the listener waits between attempts. By default it
        waits that long unless close() is called. Tests pass their own.

        on_fatal() is called, on the listening thread, if the listener can't be
        started again for a reason retrying won't fix (the port was taken). Then
        `failure` says why.
        """
        self.host = host
        self.port = port
        self.failure: OSError | None = None
        self._log = log
        self._wait = wait or self._wait_unless_closed
        self._on_fatal = on_fatal
        self._lock = threading.Lock()
        self._listener = None
        self._thread = None
        self._closing = threading.Event()
        self._connection = None
        self._peer = None
        self._unsent = b""  # the rest of a packet only partly sent

    @property
    def connected(self) -> bool:
        return self._connection is not None

    def start(self):
        """Starts listening in the background.

        Raises PortTakenError if the port is taken, and OSError for an address that
        can never work. If the address doesn't exist yet, it keeps trying, and says so.
        """
        failed = None
        try:
            self._listen()
        except OSError as error:
            if not _worth_retrying(error):
                raise
            failed = error
            self._log_listen_failure(error)
        else:
            self._log_listening()
        self._thread = threading.Thread(
            target=self._run, args=(failed,), name="pi-link", daemon=True
        )
        self._thread.start()

    def send(self, packet: bytes) -> bool:
        """Sends one packet if the Pi is connected and has room for it. Returns
        whether it went.

        Never blocks and never raises for a connection problem. If the send buffer
        is full, the packet is skipped. A packet is never split: if only part of one
        went, the rest goes before anything new.
        """
        lost = None
        with self._lock:
            connection = self._connection
            if connection is None:
                return False
            try:
                if self._unsent:
                    self._unsent = self._unsent[connection.send(self._unsent) :]
                    if self._unsent:
                        return False
                sent = connection.send(packet)
                self._unsent = packet[sent:]
                return True
            except BlockingIOError:
                return False  # full: skip this packet
            except OSError as error:
                lost = error
                self._drop_locked()
            except BaseException:
                # Such as Ctrl+C, part-way through: what was sent is unknown, so
                # anything more could split a packet.
                self._drop_locked()
                raise
        self._log(f"Pi disconnected: {lost}")
        return False

    def close(self, last_packet: bytes | None = None):
        """Sends last_packet if it can, then closes the connection and stops
        listening. Takes about LAST_SEND_TIMEOUT_S at most."""
        self._closing.set()
        with self._lock:
            connection, unsent = self._connection, self._unsent
            self._connection, self._unsent = None, b""
        if connection is not None:
            if last_packet is not None:
                try:
                    connection.settimeout(LAST_SEND_TIMEOUT_S)
                    connection.sendall(unsent + last_packet)
                except OSError:
                    pass
            _close(connection)
        with self._lock:
            listener, self._listener = self._listener, None
        if listener is not None:
            _close(listener)
        if self._thread is not None:
            self._thread.join(ACCEPT_POLL_S * 2)

    def _listen(self):
        """Opens the listening socket. Raises OSError, PortTakenError if the port is
        taken."""
        listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        try:
            # Not on Windows: there it lets two programs share the port.
            if os.name != "nt":
                listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            listener.bind((self.host, self.port))
            listener.listen(1)
            listener.settimeout(ACCEPT_POLL_S)
        except OSError as error:
            listener.close()
            if error.errno in _PORT_TAKEN:
                raise PortTakenError(
                    f"port {self.port} is already taken, probably by "
                    "laptop_server.py or a second Input Processor. Stop it, then "
                    f"start this again ({error})"
                ) from error
            raise
        with self._lock:
            if not self._closing.is_set():
                self._listener = listener
                self.port = listener.getsockname()[1]  # the real one, if 0 was asked
                return
        _close(listener)

    def _log_listening(self):
        self._log(f"Waiting for the Pi to connect to {self.host}:{self.port}")

    def _log_listen_failure(self, error: OSError):
        self._log(
            f"Can't listen on {self.host}:{self.port} yet ({error}). Is the cable "
            "in? Trying again."
        )

    def _run(self, failed: OSError | None = None):
        """Listens, accepts connections, and starts listening again if that breaks.
        failed is why start() couldn't listen, if it couldn't."""
        waits = _listen_waits()
        last_error = None
        if failed is not None:
            last_error = str(failed)
            self._wait(next(waits))
        while not self._closing.is_set():
            if self._listener is None:
                try:
                    self._listen()
                except PortTakenError as error:
                    self._give_up(error)
                    return
                except OSError as error:
                    if str(error) != last_error:  # say it once, not every attempt
                        last_error = str(error)
                        self._log_listen_failure(error)
                    self._wait(next(waits))
                    continue
                if self._closing.is_set():
                    return
                waits, last_error = _listen_waits(), None
                self._log_listening()
            try:
                self._accept_one()
            except OSError as error:
                with self._lock:
                    listener, self._listener = self._listener, None
                if listener is not None:
                    _close(listener)
                if self._closing.is_set():
                    return
                self._log(f"Stopped listening for the Pi ({error}). Starting again.")
                self._wait(next(waits))

    def _give_up(self, error: OSError):
        self.failure = error
        self._log(f"Can't listen for the Pi: {error}")
        if self._on_fatal is not None:
            self._on_fatal()

    def _accept_one(self):
        """Waits up to ACCEPT_POLL_S for a Pi. Raises OSError if the listener broke."""
        listener = self._listener
        if listener is None:
            return
        try:
            connection, peer = listener.accept()
        except socket.timeout:
            return
        except OSError:
            if self._closing.is_set():
                return
            raise
        try:
            connection.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            connection.setsockopt(
                socket.SOL_SOCKET, socket.SO_SNDBUF, SEND_BUFFER_BYTES
            )
            connection.setblocking(False)
        except OSError as error:
            self._log(f"Pi connection failed while setting it up: {error}")
            _close(connection)
            return
        with self._lock:
            if self._closing.is_set():
                _close(connection)
                return
            old, old_peer = self._connection, self._peer
            self._connection, self._peer, self._unsent = connection, peer, b""
        if old is not None:
            # The Pi has connected again, so the old connection is dead or stale
            # (an unplugged cable doesn't close it). Whatever it hadn't taken is lost.
            _close(old)
            self._log(
                f"Pi connected from {peer[0]}:{peer[1]}, replacing the connection "
                f"from {old_peer[0]}:{old_peer[1]}"
            )
        else:
            self._log(f"Pi connected from {peer[0]}:{peer[1]}")

    def _wait_unless_closed(self, seconds: float):
        self._closing.wait(seconds)

    def _drop_locked(self):
        _close(self._connection)
        self._connection, self._peer, self._unsent = None, None, b""


def _worth_retrying(error: OSError) -> bool:
    """Whether listening could work later: not if the port is taken, or the address
    is nonsense."""
    return not isinstance(error, (PortTakenError, socket.gaierror))


def _close(sock: socket.socket):
    try:
        sock.close()
    except OSError:
        pass
