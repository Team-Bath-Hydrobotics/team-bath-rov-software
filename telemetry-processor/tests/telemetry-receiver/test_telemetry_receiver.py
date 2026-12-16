import pickle
import queue
import socket
import struct
import threading
import time
import types

import pytest
from common.data_interface import ROVData, Vector3
from common.network.network_type import NetworkEnum
from input import telemetry_receiver as receiver_module
from input.telemetry_receiver import TelemetryReceiver

LOCALHOST = "127.0.0.1"
_real_sleep = time.sleep  


def frame(obj) -> bytes:
    """Encode an object exactly like the ROV does: length prefix + pickle."""
    payload = pickle.dumps(obj)
    return struct.pack("Q", len(payload)) + payload


def free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind((LOCALHOST, 0))
        return s.getsockname()[1]


def wait_for(condition, timeout=5.0, interval=0.02, message="condition"):
    deadline = time.time() + timeout
    while time.time() < deadline:
        result = condition()
        if result:
            return result
        _real_sleep(interval)
    raise AssertionError(f"Timed out after {timeout}s waiting for {message}")


class MockROVServer:
    """Pretends to be the Jetson: listens, accepts the receiver, sends frames."""

    def __init__(self, port: int = 0):
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self.sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self.sock.bind((LOCALHOST, port))
        self.sock.listen(1)
        self.port = self.sock.getsockname()[1]
        self.conn = None

    def accept(self, timeout=5.0):
        """Wait for the receiver to (re)connect."""
        self.sock.settimeout(timeout)
        self.conn, _ = self.sock.accept()
        return self.conn

    def send(self, obj):
        self.conn.sendall(frame(obj))

    def send_raw(self, data: bytes):
        self.conn.sendall(data)

    def drop_connection(self):
        if self.conn:
            self.conn.close()
            self.conn = None

    def close(self):
        self.drop_connection()
        self.sock.close()




@pytest.fixture(autouse=True)
def fast_receiver_sleeps(monkeypatch):
    """The receiver sleeps 2s/5s between reconnect attempts. Cap at 0.1s."""
    fast = types.SimpleNamespace(sleep=lambda s: _real_sleep(min(s, 0.1)))
    monkeypatch.setattr(receiver_module, "time", fast)


@pytest.fixture
def rov():
    server = MockROVServer()
    yield server
    server.close()


@pytest.fixture
def received():
    """Everything the receiver passes to its callback."""
    return queue.Queue()


@pytest.fixture
def make_receiver(received):
    created = []

    def _make(port, network=NetworkEnum.TCP, callback="default", **kwargs):
        receiver = TelemetryReceiver(
            host=LOCALHOST,
            port=port,
            network_type=network,
            callback=received.put if callback == "default" else callback,
            **kwargs,
        )
        receiver.start()
        created.append(receiver)
        return receiver

    yield _make

    for receiver in created:
        receiver.stop()


@pytest.fixture
def connected(rov, make_receiver):
    """A started receiver that is already connected to the mock ROV"""
    receiver = make_receiver(rov.port)
    rov.accept()
    return receiver


def get(received: queue.Queue, timeout=3.0):
    try:
        return received.get(timeout=timeout)
    except queue.Empty:
        raise AssertionError(f"No callback within {timeout}s")


#Testing TCP while simulation in use

def test_receiver_connects_out_to_the_rov(rov, make_receiver):
    """The receiver is a client: the mock ROV sees an incoming connection"""
    make_receiver(rov.port)
    conn = rov.accept()
    assert conn is not None


def test_message_is_unpickled_and_passed_to_callback(rov, connected, received):
    sent = ROVData(depth=12.5, attitude=Vector3(1.0, 2.0, 3.0))

    rov.send(sent)

    assert get(received) == sent


def test_every_field_survives_the_round_trip(rov, connected, received):
    sent = ROVData(
        attitude=Vector3(1, 2, 3),
        angular_acceleration=Vector3(4, 5, 6),
        angular_velocity=Vector3(7, 8, 9),
        acceleration=Vector3(10, 11, 12),
        velocity=Vector3(13, 14, 15),
        depth=16.5,
        ambient_temperature=17.5,
        ambient_pressure=18.5,
        internal_temperature=19.5,
        cardinal_direction=20.5,
        grove_water_sensor=1,
        actuator_1=-1.0,
        actuator_6=-6.0,
    )

    rov.send(sent)

    assert get(received) == sent


def test_messages_arrive_in_order(rov, connected, received):
    for i in range(1, 6):
        rov.send(ROVData(depth=float(i)))
        assert get(received).depth == float(i)  # wait so each is its own recv


def test_callback_none_does_not_crash(rov, make_receiver):
    receiver = make_receiver(rov.port, callback=None)
    rov.accept()
    rov.send(ROVData(depth=1.0))
    _real_sleep(0.3)
    assert receiver.receive_thread.is_alive()



#Testing bad inputs for the  

GARBAGE_HEADER = struct.pack("Q", 50)


@pytest.mark.parametrize(
    "bad_bytes",
    [
        b"abc",  
        GARBAGE_HEADER + b"this is not a pickle at all......................",
        struct.pack("Q", 10_000) + pickle.dumps(ROVData())[:20],  # truncated
        struct.pack("Q", 0),  
        b"\x00" * 64,
    ],
    ids=["short-header", "garbage-pickle", "length-lies", "zero-length", "zeros"],
)
def test_receiver_survives_bad_frame_and_keeps_working(
    rov, connected, received, bad_bytes
):
    rov.send_raw(bad_bytes)
    _real_sleep(0.3)  

    rov.send(ROVData(depth=42.0))

    assert get(received).depth == 42.0
    assert connected.receive_thread.is_alive()


def test_callback_exception_does_not_kill_receiver(rov, make_receiver):
    seen = queue.Queue()

    def flaky(data):
        seen.put(data.depth)
        if data.depth == 13.0:
            raise RuntimeError("callback blew up")

    make_receiver(rov.port, callback=flaky)
    rov.accept()

    rov.send(ROVData(depth=13.0))
    assert get(seen) == 13.0
    rov.send(ROVData(depth=14.0))
    assert get(seen) == 14.0


@pytest.mark.xfail(
    reason="Receiver never checks the type: any pickle is handed to the callback",
    strict=False,
)
def test_non_rovdata_payload_is_not_passed_to_callback(rov, connected, received):
    rov.send("this is a string, not ROVData")
    with pytest.raises(AssertionError):
        get(received, timeout=0.5)  #expected: nothing arrives



#TCP tests 

@pytest.mark.xfail(
    reason="_process_data handles one frame per recv(); a second frame in the "
    "same recv is silently discarded",
    strict=False,
)
def test_two_messages_in_one_recv_are_both_delivered(rov, connected, received):
    rov.send_raw(frame(ROVData(depth=1.0)) + frame(ROVData(depth=2.0)))

    assert get(received).depth == 1.0
    assert get(received).depth == 2.0


@pytest.mark.xfail(
    reason="A frame split across two recv() calls is dropped: nothing buffers "
    "partial frames",
    strict=False,
)
def test_message_split_across_two_recvs_is_delivered(rov, connected, received):
    data = frame(ROVData(depth=7.0))
    half = len(data) // 2

    rov.send_raw(data[:half])
    _real_sleep(0.2)
    rov.send_raw(data[half:])

    assert get(received).depth == 7.0


#Recovery test if ROV drops/ROV not up yet

def test_receiver_reconnects_after_rov_closes_connection(rov, connected, received):
    rov.send(ROVData(depth=1.0))
    assert get(received).depth == 1.0

    rov.drop_connection()  
    rov.accept(timeout=5)  
    rov.send(ROVData(depth=2.0))

    assert get(received).depth == 2.0


def test_receiver_connects_when_rov_starts_late(received, make_receiver):
    """Receiver starts first; the ROV only comes up afterwards."""
    port = free_port()
    make_receiver(port)  

    _real_sleep(0.5)
    late_rov = MockROVServer(port)
    try:
        late_rov.accept(timeout=10)
        late_rov.send(ROVData(depth=3.0))
        assert get(received).depth == 3.0
    finally:
        late_rov.close()



#Lifecycle

def test_stop_without_start_does_not_raise():
    receiver = TelemetryReceiver(
        host=LOCALHOST,
        port=free_port(),
        network_type=NetworkEnum.TCP,
        callback=lambda d: None,
    )
    receiver.stop()


def test_stop_closes_the_socket(connected):
    connected.stop()
    assert connected.socket is None
    assert connected.running is False


@pytest.mark.xfail(
    reason="close() from another thread does not wake a blocked recv() on Linux, "
    "so data arriving after stop() can still reach the callback",
    strict=False,
)
def test_no_callbacks_after_stop(rov, connected, received):
    rov.send(ROVData(depth=1.0))
    get(received)

    connected.stop()
    _real_sleep(0.2)
    rov.send(ROVData(depth=99.0))

    with pytest.raises(AssertionError):
        get(received, timeout=0.7)  #expected: nothing arrives


@pytest.mark.xfail(
    reason="The receive thread stays blocked in recv() after stop() until the "
    "ROV sends or closes",
    strict=False,
)
def test_receive_thread_exits_after_stop(rov, connected, received):
    rov.send(ROVData(depth=1.0))
    get(received)  #proves the thread is now blocked inside recv()

    connected.stop()
    connected.receive_thread.join(timeout=2)
    assert not connected.receive_thread.is_alive()


#UDP path 
def test_udp_decodes_datagrams_from_the_connected_peer(received, make_receiver):
    rov_sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    rov_sock.bind((LOCALHOST, 0))
    port = rov_sock.getsockname()[1]
    try:
        receiver = make_receiver(port, network=NetworkEnum.UDP)
        wait_for(lambda: receiver.socket is not None, message="UDP socket")
        local_addr = receiver.socket.getsockname()

        rov_sock.sendto(frame(ROVData(depth=5.5)), local_addr)

        assert get(received).depth == 5.5
    finally:
        rov_sock.close()



#Process data directly -> not using sockets
def test_process_data_ignores_data_shorter_than_header():
    seen = []
    receiver = TelemetryReceiver(
        LOCALHOST, 1, NetworkEnum.TCP, callback=seen.append
    )
    receiver._process_data(b"1234567")
    assert seen == []


def test_process_data_calls_callback_with_unpickled_object():
    seen = []
    receiver = TelemetryReceiver(
        LOCALHOST, 1, NetworkEnum.TCP, callback=seen.append
    )
    receiver._process_data(frame(ROVData(depth=8.0)))
    assert seen == [ROVData(depth=8.0)]


def test_process_data_raises_on_garbage_instead_of_swallowing():
    """Documents that decode errors propagate to _receive_loop's catch-all."""
    receiver = TelemetryReceiver(LOCALHOST, 1, NetworkEnum.TCP, callback=print)
    with pytest.raises(Exception):
        receiver._process_data(struct.pack("Q", 20) + b"x" * 20)