"""Unit tests for rtsp.rtsp_client.RTSPClient.

ffmpeg, threads, the clock and sleeps are all faked, so no network, video or
real waiting is involved.
"""

import subprocess
import threading
import types

import numpy as np
import pytest
from data_interface.frame_metadata import FrameMetadata
from filters.basic_filters import Filter
from rtsp import rtsp_client as rc
from rtsp.rtsp_client import RTSPClient

WIDTH, HEIGHT = 4, 2
FRAME_SIZE = WIDTH * HEIGHT * 3


# ----------------------------------------------------------------------
# Fakes
# ----------------------------------------------------------------------
class FakeStdout:
    """stdout pipe that returns pre-set chunks, then EOF."""

    def __init__(self, chunks):
        self.chunks = list(chunks)
        self.closed = False

    def read(self, n):
        if not self.chunks:
            return b""
        chunk = self.chunks.pop(0)
        if len(chunk) > n:
            self.chunks.insert(0, chunk[n:])
            chunk = chunk[:n]
        return chunk

    def close(self):
        self.closed = True


class FakeStderr:
    def __init__(self, lines=(), error=None):
        self.lines = list(lines)
        self.error = error
        self.closed = False

    def readline(self):
        if self.error:
            raise self.error
        return self.lines.pop(0) if self.lines else b""

    def close(self):
        self.closed = True


class FakeProcess:
    def __init__(self, chunks=(), stderr_lines=(), exited=False, hangs=False):
        self.stdout = FakeStdout(chunks)
        self.stderr = FakeStderr(stderr_lines)
        self.returncode = 0 if exited else None
        self.hangs = hangs  # ignores terminate(), like a stuck ffmpeg
        self.calls = []

    def poll(self):
        return self.returncode

    def terminate(self):
        self.calls.append("terminate")
        if not self.hangs:
            self.returncode = -15

    def kill(self):
        self.calls.append("kill")
        self.returncode = -9

    def wait(self, timeout=None):
        self.calls.append("wait")
        if self.returncode is None:
            raise subprocess.TimeoutExpired("ffmpeg", timeout)
        return self.returncode


class FakeQueue:
    def __init__(self):
        self.items = []

    def put(self, item):
        self.items.append(item)


class SpyFilter:
    def __init__(self):
        self.frames = []

    def apply(self, frame):
        self.frames.append(frame)
        return frame


class FailingFilter:
    def apply(self, frame):
        raise ValueError("bad frame")


class RecordingThread:
    """Stands in for threading.Thread; records instead of running."""

    created = []

    def __init__(self, target=None, args=(), name=None, daemon=None):
        self.target, self.args, self.name, self.daemon = target, args, name, daemon
        self.started = False
        self.joined_with = None
        RecordingThread.created.append(self)

    def start(self):
        self.started = True

    def join(self, timeout=None):
        self.joined_with = timeout


class ImmediateThread(RecordingThread):
    """Runs its target synchronously on start()."""

    def start(self):
        self.started = True
        self.target(*self.args)


class ScriptedEvent:
    """Event whose wait() returns False ``waits`` times, then True."""

    def __init__(self, waits):
        self.waits = waits

    def wait(self, timeout=None):
        if self.waits == 0:
            return True
        self.waits -= 1
        return False


def frame_bytes(value):
    return bytes([value]) * FRAME_SIZE


def make_client(**overrides):
    kwargs = dict(
        host_ip="127.0.0.1",
        stream_id="1",
        stream_path="usb_0",
        input_config={"width": WIDTH, "height": HEIGHT, "fps": 30, "format": "mono"},
        output_config={"width": WIDTH, "height": HEIGHT, "fps": 25},
        frame_queue=FakeQueue(),
        resilience_config={},
        filter=Filter([]),
    )
    kwargs.update(overrides)
    return RTSPClient(**kwargs)


@pytest.fixture
def fake_threads(monkeypatch):
    """Replace rtsp_client's threading.Thread with a recorder."""
    RecordingThread.created = []
    monkeypatch.setattr(
        rc,
        "threading",
        types.SimpleNamespace(Thread=RecordingThread, Event=threading.Event),
    )
    return RecordingThread.created


@pytest.fixture
def immediate_threads(monkeypatch):
    """Replace rtsp_client's threading.Thread with one that runs inline."""
    RecordingThread.created = []
    monkeypatch.setattr(
        rc,
        "threading",
        types.SimpleNamespace(Thread=ImmediateThread, Event=threading.Event),
    )
    return RecordingThread.created


# ----------------------------------------------------------------------
# Construction and config
# ----------------------------------------------------------------------
class TestConstruction:
    def test_url_from_host_port_and_path(self):
        client = make_client(host_ip="10.0.0.2", port=9554, stream_path="csi_0")
        assert client.url == "rtsp://10.0.0.2:9554/csi_0"

    def test_slashes_around_stream_path_are_stripped(self):
        assert make_client(stream_path="/usb_1/").url.endswith(":8554/usb_1")

    def test_defaults_to_port_8554_over_udp(self):
        client = make_client()
        assert client.port == 8554
        assert client.transport == "udp"

    def test_resilience_defaults(self):
        client = make_client()
        assert client.max_frame_errors == 100
        assert client.base_delay_ms == 500
        assert client.max_delay_ms == 30000
        assert client.max_consecutive_failures == 10
        assert client.extended_cooldown_ms == 60000
        assert client.stall_timeout_ms == 5000

    def test_resilience_values_from_config(self):
        client = make_client(
            resilience_config={
                "max_frame_errors": 3,
                "base_delay_ms": 100,
                "max_delay_ms": 1000,
                "max_consecutive_failures": 4,
                "extended_cooldown_ms": 2000,
                "stall_timeout_ms": 750,
            }
        )
        assert (
            client.max_frame_errors,
            client.base_delay_ms,
            client.max_delay_ms,
            client.max_consecutive_failures,
            client.extended_cooldown_ms,
            client.stall_timeout_ms,
        ) == (3, 100, 1000, 4, 2000, 750)

    def test_frame_size_is_always_three_bytes_per_pixel(self):
        # ffmpeg outputs bgr24 whatever the camera's configured format.
        client = make_client(input_config={"width": 10, "height": 5, "format": "gray"})
        assert client.frame_size == 10 * 5 * 3

    def test_not_running_until_started(self):
        assert make_client().running is False


# ----------------------------------------------------------------------
# ffmpeg command
# ----------------------------------------------------------------------
class TestFfmpegCommand:
    def option(self, cmd, flag):
        return cmd[cmd.index(flag) + 1]

    def test_reads_the_rtsp_url(self):
        cmd = make_client().build_ffmpeg_command()
        assert cmd[0] == "ffmpeg"
        assert self.option(cmd, "-i") == "rtsp://127.0.0.1:8554/usb_0"

    def test_uses_rtp_over_udp(self):
        cmd = make_client().build_ffmpeg_command()
        assert self.option(cmd, "-rtsp_transport") == "udp"

    def test_transport_can_be_changed(self):
        cmd = make_client(transport="tcp").build_ffmpeg_command()
        assert self.option(cmd, "-rtsp_transport") == "tcp"

    def test_stall_timeout_is_passed_in_microseconds(self):
        client = make_client(resilience_config={"stall_timeout_ms": 1500})
        assert self.option(client.build_ffmpeg_command(), "-timeout") == "1500000"

    def test_input_options_come_before_the_input(self):
        cmd = make_client().build_ffmpeg_command()
        input_index = cmd.index("-i")
        for flag in ("-rtsp_transport", "-timeout", "-fflags", "-flags", "-probesize"):
            assert cmd.index(flag) < input_index, flag

    def test_low_latency_options(self):
        cmd = make_client().build_ffmpeg_command()
        assert self.option(cmd, "-fflags") == "nobuffer"
        assert self.option(cmd, "-flags") == "low_delay"
        assert self.option(cmd, "-probesize") == "32"
        assert self.option(cmd, "-analyzeduration") == "0"

    def test_scales_to_the_configured_input_size(self):
        # The Pi passes H.264 USB cameras through unscaled, so the real size
        # can differ from the config. Scaling keeps every frame the same size.
        cmd = make_client(
            input_config={"width": 640, "height": 480}
        ).build_ffmpeg_command()
        assert self.option(cmd, "-vf") == "scale=640:480"

    def test_writes_raw_bgr24_video_only_to_stdout(self):
        cmd = make_client().build_ffmpeg_command()
        assert "-an" in cmd
        assert self.option(cmd, "-f") == "rawvideo"
        assert self.option(cmd, "-pix_fmt") == "bgr24"
        assert cmd[-1] == "pipe:1"

    def test_passes_frames_through_without_frame_rate_conversion(self):
        # Without this, ffmpeg's default constant-frame-rate output duplicates
        # frames to fill timestamp gaps, and the queue drops them (about 150
        # every 5 seconds).
        cmd = make_client().build_ffmpeg_command()
        assert self.option(cmd, "-fps_mode") == "passthrough"
        # An output option: it must come after the input and before the format.
        assert cmd.index("-i") < cmd.index("-fps_mode") < cmd.index("-f")

    def test_never_reads_stdin(self):
        assert "-nostdin" in make_client().build_ffmpeg_command()


# ----------------------------------------------------------------------
# Starting and stopping ffmpeg
# ----------------------------------------------------------------------
class TestStartDecoder:
    def test_starts_ffmpeg_with_pipes(self, monkeypatch, fake_threads):
        calls = []
        process = FakeProcess()

        def fake_popen(cmd, **kwargs):
            calls.append((cmd, kwargs))
            return process

        monkeypatch.setattr(rc.subprocess, "Popen", fake_popen)
        client = make_client()

        assert client.start_decoder_ffmpeg() is process
        cmd, kwargs = calls[0]
        assert cmd == client.build_ffmpeg_command()
        assert kwargs["stdin"] == subprocess.DEVNULL
        assert kwargs["stdout"] == subprocess.PIPE
        assert kwargs["stderr"] == subprocess.PIPE
        assert client.decoder_ffmpeg_process is process
        assert client.decoder_ffmpeg_alive is True

    def test_starts_a_stderr_reader_for_the_process(self, monkeypatch, fake_threads):
        process = FakeProcess()
        monkeypatch.setattr(rc.subprocess, "Popen", lambda cmd, **kw: process)
        make_client().start_decoder_ffmpeg()

        (reader,) = fake_threads
        assert reader.started and reader.daemon
        assert reader.args == (process,)

    def test_failed_start_raises_and_clears_the_process(self, monkeypatch):
        def broken_popen(cmd, **kwargs):
            raise FileNotFoundError("ffmpeg not found")

        monkeypatch.setattr(rc.subprocess, "Popen", broken_popen)
        client = make_client()

        with pytest.raises(FileNotFoundError):
            client.start_decoder_ffmpeg()
        assert client.decoder_ffmpeg_process is None
        assert client.decoder_ffmpeg_alive is False

    def test_replaces_a_previous_process(self, monkeypatch, fake_threads):
        old, new = FakeProcess(), FakeProcess()
        monkeypatch.setattr(rc.subprocess, "Popen", lambda cmd, **kw: new)
        client = make_client()
        client.decoder_ffmpeg_process = old

        client.start_decoder_ffmpeg()

        assert "terminate" in old.calls
        assert client.decoder_ffmpeg_process is new


class TestStopDecoder:
    def test_terminates_waits_and_closes_pipes(self):
        client = make_client()
        process = FakeProcess()
        client.decoder_ffmpeg_process = process
        client.decoder_ffmpeg_alive = True

        client.stop_decoder_ffmpeg()

        assert process.calls == ["terminate", "wait"]
        assert process.stdout.closed and process.stderr.closed
        assert client.decoder_ffmpeg_process is None
        assert client.decoder_ffmpeg_alive is False

    def test_kills_ffmpeg_that_ignores_terminate(self):
        client = make_client()
        process = FakeProcess(hangs=True)
        client.decoder_ffmpeg_process = process

        client.stop_decoder_ffmpeg()

        assert process.calls == ["terminate", "wait", "kill", "wait"]

    def test_does_not_terminate_an_exited_process(self):
        client = make_client()
        process = FakeProcess(exited=True)
        client.decoder_ffmpeg_process = process

        client.stop_decoder_ffmpeg()

        assert process.calls == []
        assert process.stdout.closed

    def test_no_process_is_a_no_op(self):
        client = make_client()
        client.stop_decoder_ffmpeg()
        assert client.decoder_ffmpeg_process is None

    def test_waits_for_the_stderr_reader_before_closing_its_pipe(self):
        # Otherwise ffmpeg's final error message (why it failed) is lost.
        client = make_client()
        process = FakeProcess(exited=True)
        order = []
        process.stderr.close = lambda: order.append("close stderr")

        class Reader:
            def join(self, timeout=None):
                order.append(("join", timeout))

        client.decoder_ffmpeg_process = process
        client._stderr_thread = Reader()

        client.stop_decoder_ffmpeg()

        assert order == [("join", 1.0), "close stderr"]
        assert client._stderr_thread is None


class TestStderrReader:
    def test_keeps_ffmpeg_error_lines(self):
        client = make_client()
        process = FakeProcess(stderr_lines=[b"first error\n", b"\n", b"second\r\n"])

        client._read_stderr(process)

        assert list(client.recent_stderr) == ["first error", "second"]

    def test_undecodable_bytes_do_not_crash(self):
        client = make_client()
        client._read_stderr(FakeProcess(stderr_lines=[b"bad \xff byte\n"]))
        assert list(client.recent_stderr) == ["bad � byte"]

    def test_keeps_only_the_most_recent_lines(self):
        client = make_client()
        lines = [f"line {i}\n".encode() for i in range(30)]

        client._read_stderr(FakeProcess(stderr_lines=lines))

        assert len(client.recent_stderr) == 20
        assert client.recent_stderr[0] == "line 10"
        assert client.recent_stderr[-1] == "line 29"

    def test_closed_pipe_ends_quietly(self):
        process = FakeProcess()
        process.stderr = FakeStderr(error=ValueError("I/O operation on closed file"))
        make_client()._read_stderr(process)  # must not raise


# ----------------------------------------------------------------------
# Decoding
# ----------------------------------------------------------------------
class TestDecodeFrames:
    def running_client(self, **overrides):
        client = make_client(**overrides)
        client.running = True
        return client

    def test_queues_every_frame_until_end_of_stream(self):
        client = self.running_client()
        process = FakeProcess([frame_bytes(1), frame_bytes(2), frame_bytes(3)])

        assert client.decode_frames(process) == 3

        queued = client.frame_queue.items
        assert [frame[0, 0, 0] for frame, _ in queued] == [1, 2, 3]
        assert all(frame.shape == (HEIGHT, WIDTH, 3) for frame, _ in queued)
        assert all(frame.dtype == np.uint8 for frame, _ in queued)

    def test_frame_ids_count_up(self):
        client = self.running_client()
        client.decode_frames(FakeProcess([frame_bytes(0)] * 3))
        assert [meta.frame_id for _, meta in client.frame_queue.items] == [1, 2, 3]

    def test_frame_ids_continue_across_sessions(self):
        client = self.running_client()
        client.decode_frames(FakeProcess([frame_bytes(0)] * 2))
        client.decode_frames(FakeProcess([frame_bytes(0)]))
        assert client.frame_queue.items[-1][1].frame_id == 3

    def test_joins_frames_split_across_reads(self):
        client = self.running_client()
        data = frame_bytes(7) + frame_bytes(8)
        chunks = [data[:5], data[5:20], data[20:]]

        assert client.decode_frames(FakeProcess(chunks)) == 2
        assert client.frame_queue.items[1][0][0, 0, 0] == 8

    def test_drops_a_truncated_last_frame(self):
        client = self.running_client()
        process = FakeProcess([frame_bytes(1), frame_bytes(2)[:-1]])

        assert client.decode_frames(process) == 1
        assert len(client.frame_queue.items) == 1

    def test_empty_stream_queues_nothing(self):
        client = self.running_client()
        assert client.decode_frames(FakeProcess([])) == 0
        assert client.frame_queue.items == []

    def test_every_frame_goes_through_the_filter(self):
        spy = SpyFilter()
        client = self.running_client(filter=spy)
        client.decode_frames(FakeProcess([frame_bytes(1), frame_bytes(2)]))
        assert len(spy.frames) == 2
        assert spy.frames[0].shape == (HEIGHT, WIDTH, 3)

    def test_filters_change_the_queued_frame(self):
        client = self.running_client(filter=Filter(["greyscale"]))
        client.decode_frames(FakeProcess([frame_bytes(9)]))
        assert client.frame_queue.items[0][0].shape == (HEIGHT, WIDTH)

    def test_gives_up_after_max_consecutive_frame_errors(self):
        client = self.running_client(
            filter=FailingFilter(), resilience_config={"max_frame_errors": 3}
        )
        process = FakeProcess([frame_bytes(0)] * 5)

        assert client.decode_frames(process) == 0
        assert len(process.stdout.chunks) == 2  # stopped after the third error

    def test_a_good_frame_resets_the_error_count(self):
        results = iter([None, None, "ok", None, None, "ok"])

        class FlakyClient(RTSPClient):
            def _parse_frame(self, frame_data):
                result = next(results)
                return np.zeros((HEIGHT, WIDTH, 3), np.uint8) if result else None

        client = FlakyClient(
            host_ip="127.0.0.1",
            stream_id="1",
            stream_path="usb_0",
            input_config={"width": WIDTH, "height": HEIGHT},
            output_config={},
            frame_queue=FakeQueue(),
            resilience_config={"max_frame_errors": 3},
            filter=Filter([]),
        )
        client.running = True

        assert client.decode_frames(FakeProcess([frame_bytes(0)] * 6)) == 2

    def test_does_nothing_when_not_running(self):
        client = make_client()  # running is False
        assert client.decode_frames(FakeProcess([frame_bytes(1)])) == 0

    def test_records_when_the_last_frame_arrived(self, monkeypatch):
        monkeypatch.setattr(rc.time, "monotonic", lambda: 123.5)
        client = self.running_client()
        client.decode_frames(FakeProcess([frame_bytes(1)]))
        assert client.last_frame_time == 123.5


class TestFrameMetadata:
    def test_metadata_matches_the_feed_config(self, monkeypatch):
        monkeypatch.setattr(rc.time, "time", lambda: 1000.0)
        client = make_client(
            stream_id="2",
            input_config={
                "width": WIDTH,
                "height": HEIGHT,
                "fps": 30,
                "format": "mono",
            },
            output_config={"width": 8, "height": 6, "fps": 25},
        )
        client.running = True
        client.decode_frames(FakeProcess([frame_bytes(1)]))

        _, metadata = client.frame_queue.items[0]
        assert metadata == FrameMetadata(
            frame_id=1,
            timestamp_received=1000.0,
            camera_type="mono",
            stream_id="2",
            original_fps=30,
            target_fps=25,
            input_width=WIDTH,
            input_height=HEIGHT,
            output_width=8,
            output_height=6,
        )


# ----------------------------------------------------------------------
# Watchdog
# ----------------------------------------------------------------------
class TestWatchdog:
    def test_kills_ffmpeg_when_frames_stop(self, monkeypatch):
        # Limit is stall_timeout_ms (5s) plus a 2s grace period: 7s.
        now = iter([10.0, 14.0, 17.0, 17.5])
        monkeypatch.setattr(rc.time, "monotonic", lambda: next(now))
        client = make_client(resilience_config={"stall_timeout_ms": 5000})
        client.last_frame_time = 10.0
        process = FakeProcess()

        client._watchdog(process, ScriptedEvent(waits=10), poll_s=0)

        assert process.calls == ["kill"]

    def test_gives_ffmpeg_time_to_report_its_own_timeout(self, monkeypatch):
        # At 6s ffmpeg's own 5s timeout should already have ended it; the
        # watchdog must not race it and hide ffmpeg's error message.
        monkeypatch.setattr(rc.time, "monotonic", lambda: 16.0)
        client = make_client(resilience_config={"stall_timeout_ms": 5000})
        client.last_frame_time = 10.0
        process = FakeProcess()

        client._watchdog(process, ScriptedEvent(waits=3), poll_s=0)

        assert process.calls == []

    def test_leaves_a_healthy_stream_alone(self, monkeypatch):
        monkeypatch.setattr(rc.time, "monotonic", lambda: 11.0)
        client = make_client(resilience_config={"stall_timeout_ms": 5000})
        client.last_frame_time = 10.0
        process = FakeProcess()

        client._watchdog(process, ScriptedEvent(waits=3), poll_s=0)

        assert process.calls == []

    def test_stops_watching_when_the_session_ends(self):
        client = make_client()
        process = FakeProcess()
        client._watchdog(process, ScriptedEvent(waits=0), poll_s=0)
        assert process.calls == []


# ----------------------------------------------------------------------
# One connection attempt
# ----------------------------------------------------------------------
class TestRunSession:
    def test_returns_frames_decoded_and_stops_ffmpeg(self, monkeypatch, fake_threads):
        process = FakeProcess([frame_bytes(1), frame_bytes(2)])
        client = make_client()
        client.running = True
        monkeypatch.setattr(client, "start_decoder_ffmpeg", lambda: process)
        stopped = []
        monkeypatch.setattr(client, "stop_decoder_ffmpeg", lambda: stopped.append(1))

        assert client.run_session() == 2
        assert stopped == [1]

    def test_starts_a_watchdog_for_the_process(self, monkeypatch, fake_threads):
        process = FakeProcess()
        client = make_client()
        client.running = True
        monkeypatch.setattr(client, "start_decoder_ffmpeg", lambda: process)

        client.run_session()

        (watchdog,) = fake_threads
        assert watchdog.target == client._watchdog
        assert watchdog.args[0] is process
        assert watchdog.started and watchdog.daemon

    def test_watchdog_is_told_when_the_session_ends(self, monkeypatch, fake_threads):
        client = make_client()
        client.running = True
        monkeypatch.setattr(client, "start_decoder_ffmpeg", lambda: FakeProcess())

        client.run_session()

        session_done = fake_threads[0].args[1]
        assert session_done.is_set()

    def test_failed_start_counts_as_zero_frames(self, monkeypatch):
        client = make_client()
        client.running = True

        def broken_start():
            raise FileNotFoundError("ffmpeg not found")

        monkeypatch.setattr(client, "start_decoder_ffmpeg", broken_start)
        stopped = []
        monkeypatch.setattr(client, "stop_decoder_ffmpeg", lambda: stopped.append(1))

        assert client.run_session() == 0
        assert stopped == [1]


# ----------------------------------------------------------------------
# Reconnect loop
# ----------------------------------------------------------------------
class ScriptedClient:
    """Drives receive_rtsp_stream with scripted session results."""

    def __init__(self, monkeypatch, results, **overrides):
        self.client = make_client(**overrides)
        self.client.running = True
        self.results = list(results)
        self.waits = []
        monkeypatch.setattr(rc.random, "uniform", lambda low, high: 0.0)
        monkeypatch.setattr(self.client, "run_session", self.run_session)
        monkeypatch.setattr(self.client, "_wait", self.wait)

    def run_session(self):
        result = self.results.pop(0)
        if not self.results:
            self.client.running = False  # last scripted session ends the loop
        return result

    def wait(self, seconds):
        self.waits.append(round(seconds, 6))
        return False


class TestReceiveLoop:
    resilience = {
        "base_delay_ms": 500,
        "max_delay_ms": 3000,
        "max_consecutive_failures": 4,
        "extended_cooldown_ms": 60000,
    }

    def test_reconnects_after_a_good_session_with_the_base_delay(self, monkeypatch):
        s = ScriptedClient(monkeypatch, [10, 10, 0], resilience_config=self.resilience)
        s.client.receive_rtsp_stream()
        assert s.waits == [0.5, 0.5]

    def test_failures_double_the_delay_up_to_the_maximum(self, monkeypatch):
        resilience = dict(self.resilience, max_consecutive_failures=10)
        s = ScriptedClient(monkeypatch, [0] * 6 + [1], resilience_config=resilience)
        s.client.receive_rtsp_stream()
        assert s.waits == [0.5, 1.0, 2.0, 3.0, 3.0, 3.0]

    def test_jitter_is_added_but_capped_at_the_maximum(self, monkeypatch):
        s = ScriptedClient(monkeypatch, [0, 0, 1], resilience_config=self.resilience)
        monkeypatch.setattr(rc.random, "uniform", lambda low, high: high)
        s.client.receive_rtsp_stream()
        assert s.waits == [0.55, 1.1]

    def test_extended_cooldown_after_max_consecutive_failures(self, monkeypatch):
        s = ScriptedClient(
            monkeypatch, [0] * 5 + [1], resilience_config=self.resilience
        )
        s.client.receive_rtsp_stream()
        # 4 failures: 3 backoffs, then the cooldown; then backoff starts over.
        assert s.waits == [0.5, 1.0, 2.0, 60.0, 0.5]

    def test_a_good_session_resets_the_backoff(self, monkeypatch):
        s = ScriptedClient(
            monkeypatch, [0, 0, 5, 0, 1], resilience_config=self.resilience
        )
        s.client.receive_rtsp_stream()
        assert s.waits == [0.5, 1.0, 0.5, 0.5]

    def test_stop_during_a_wait_ends_the_loop(self, monkeypatch):
        s = ScriptedClient(monkeypatch, [0, 0, 0], resilience_config=self.resilience)
        monkeypatch.setattr(s.client, "_wait", lambda seconds: True)
        s.client.receive_rtsp_stream()
        assert len(s.results) == 2  # only the first session ran

    def test_does_not_wait_after_being_stopped(self, monkeypatch):
        s = ScriptedClient(monkeypatch, [0], resilience_config=self.resilience)
        s.client.receive_rtsp_stream()
        assert s.waits == []

    def test_does_nothing_when_not_running(self, monkeypatch):
        s = ScriptedClient(monkeypatch, [1], resilience_config=self.resilience)
        s.client.running = False
        s.client.receive_rtsp_stream()
        assert s.results == [1]


# ----------------------------------------------------------------------
# start() and stop()
# ----------------------------------------------------------------------
class TestLifecycle:
    def test_start_runs_the_receive_loop_in_a_daemon_thread(self, fake_threads):
        client = make_client()
        client.start()

        (thread,) = fake_threads
        assert client.running is True
        assert thread.target == client.receive_rtsp_stream
        assert thread.started and thread.daemon

    def test_stop_ends_running_and_stops_ffmpeg(self):
        client = make_client()
        client.running = True
        process = FakeProcess()
        client.decoder_ffmpeg_process = process

        client.stop()

        assert client.running is False
        assert "terminate" in process.calls
        assert client.decoder_ffmpeg_process is None

    def test_stop_interrupts_a_wait(self):
        client = make_client()
        client.stop()
        assert client._wait(60) is True  # returns at once, not after 60s

    def test_start_after_stop_clears_the_stop_signal(self, fake_threads):
        client = make_client()
        client.stop()
        client.start()
        assert client._wait(0) is False

    def test_stop_unblocks_a_decode_loop(self, immediate_threads, monkeypatch):
        """stop() from another thread ends the session promptly."""
        client = make_client()
        client.running = True
        process = FakeProcess([frame_bytes(1)])

        def read_then_stop(n):
            client.stop()  # e.g. Ctrl+C while ffmpeg is streaming
            return b""

        process.stdout.read = read_then_stop
        client.decoder_ffmpeg_process = process

        assert client.decode_frames(process) == 0
        assert client.running is False
