"""The Pi's connection: listening for it, and sending it packets.

The Pi connects to the laptop, so the Input Processor listens. The sending loop only
calls send(), which never blocks and never raises for a connection problem.

In this build: one connection at a time, and a Pi that disconnects can connect
again. Build 3 adds retrying the listener, the port-taken message, and a new
connection replacing a live one.
"""

import os
import socket
import threading
import traceback

# The Pi's packets are 64 bytes. A small send buffer means few packets wait in it, so
# little old input arrives after a stalled link recovers.
SEND_BUFFER_BYTES = 512

# How often the listening thread checks whether it should stop.
ACCEPT_POLL_S = 0.2

# How long close() may spend sending the last packet.
LAST_SEND_TIMEOUT_S = 0.3


class PiLink:
    """Listens for the Pi, and sends it packets without ever blocking."""

    def __init__(self, host: str, port: int, log):
        self.host = host
        self.port = port
        self._log = log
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
        """Starts listening. Raises OSError if it can't."""
        listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        try:
            # Not on Windows: there it lets two programs share the port.
            if os.name != "nt":
                listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            listener.bind((self.host, self.port))
            listener.listen(1)
            listener.settimeout(ACCEPT_POLL_S)
        except OSError:
            listener.close()
            raise
        self._listener = listener
        self.port = listener.getsockname()[1]  # the real one, if 0 was asked for
        self._thread = threading.Thread(
            target=self._accept_loop, name="pi-link", daemon=True
        )
        self._thread.start()
        self._log(f"Waiting for the Pi to connect to {self.host}:{self.port}")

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
        if self._listener is not None:
            _close(self._listener)
        if self._thread is not None:
            self._thread.join(ACCEPT_POLL_S * 2)

    def _accept_loop(self):
        while not self._closing.is_set():
            if self._connection is not None:
                # One connection at a time. A second Pi waits until this one goes.
                self._closing.wait(ACCEPT_POLL_S)
                continue
            try:
                connection, peer = self._listener.accept()
            except socket.timeout:
                continue
            except OSError:
                if not self._closing.is_set():
                    self._log(
                        "Stopped listening for the Pi; restart the Input Processor:\n"
                        + traceback.format_exc()
                    )
                return
            try:
                connection.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
                connection.setsockopt(
                    socket.SOL_SOCKET, socket.SO_SNDBUF, SEND_BUFFER_BYTES
                )
                connection.setblocking(False)
            except OSError as error:
                self._log(f"Pi connection failed while setting it up: {error}")
                _close(connection)
                continue
            with self._lock:
                if self._closing.is_set():
                    _close(connection)
                    return
                self._connection, self._peer, self._unsent = connection, peer, b""
            self._log(f"Pi connected from {peer[0]}:{peer[1]}")

    def _drop_locked(self):
        _close(self._connection)
        self._connection, self._peer, self._unsent = None, None, b""


def _close(sock: socket.socket):
    try:
        sock.close()
    except OSError:
        pass
