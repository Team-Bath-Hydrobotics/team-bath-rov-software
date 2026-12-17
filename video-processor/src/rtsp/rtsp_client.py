import collections
import random
import subprocess
import sys
import threading
import time
from typing import Dict, List, Optional

import numpy as np
from back_pressure_queue import BackpressureQueue
from data_interface.frame_metadata import FrameMetadata
from filters.basic_filters import Filter
from mpegts.mpegts_base import MPEGTSBase

DEFAULT_RTSP_PORT = 8554
DEFAULT_TRANSPORT = "udp"
DEFAULT_STALL_TIMEOUT_MS = 5000
# The watchdog is a backstop for ffmpeg's own -timeout, so it waits a little
# longer; otherwise it kills ffmpeg just before ffmpeg reports why it failed.
WATCHDOG_GRACE_MS = 2000
STDERR_JOIN_TIMEOUT_S = 1.0
BYTES_PER_PIXEL = 3  # ffmpeg always outputs bgr24
STDERR_LINES_KEPT = 20


class RTSPClient(MPEGTSBase):
    """Receives one camera's RTSP stream and decodes it into BGR frames.

    ffmpeg connects to ``rtsp://<host_ip>:<port>/<stream_path>``, receives the
    H.264 video as RTP over UDP, and writes raw bgr24 frames scaled to the
    configured input size. Each frame is filtered and put on the feed's
    frame queue together with its metadata. If the stream fails or stalls,
    ffmpeg is restarted with exponential backoff.
    """

    def __init__(
        self,
        host_ip: str,
        stream_id,
        stream_path: str,
        input_config: Dict,
        output_config: Dict,
        frame_queue: BackpressureQueue,
        resilience_config: Dict,
        filter: Filter,
        port: int = DEFAULT_RTSP_PORT,
        transport: str = DEFAULT_TRANSPORT,
    ):
        super().__init__(stream_id, port, input_config, output_config, frame_queue)
        self.host_ip = host_ip
        self.stream_path = stream_path.strip("/")
        self.transport = transport
        self.filter = filter

        self.max_frame_errors = resilience_config.get("max_frame_errors", 100)
        self.base_delay_ms = resilience_config.get("base_delay_ms", 500)
        self.max_delay_ms = resilience_config.get("max_delay_ms", 30000)
        self.max_consecutive_failures = resilience_config.get(
            "max_consecutive_failures", 10
        )
        self.extended_cooldown_ms = resilience_config.get("extended_cooldown_ms", 60000)
        self.stall_timeout_ms = resilience_config.get(
            "stall_timeout_ms", DEFAULT_STALL_TIMEOUT_MS
        )

        self.frame_size = self.input_width * self.input_height * BYTES_PER_PIXEL
        self.last_frame_time = 0.0
        self.recent_stderr = collections.deque(maxlen=STDERR_LINES_KEPT)
        self._stop_event = threading.Event()
        self._receive_thread: Optional[threading.Thread] = None
        self._stderr_thread: Optional[threading.Thread] = None

    @property
    def url(self) -> str:
        return f"rtsp://{self.host_ip}:{self.port}/{self.stream_path}"

    # ------------------------------------------------------------------
    # Lifecycle
    # ------------------------------------------------------------------
    def start(self):
        """Start receiving in a background thread."""
        self.running = True
        self._stop_event.clear()
        self._receive_thread = threading.Thread(
            target=self.receive_rtsp_stream,
            name=f"rtsp-client-{self.stream_id}",
            daemon=True,
        )
        self._receive_thread.start()

    def stop(self):
        """Stop receiving and shut ffmpeg down."""
        self.running = False
        self._stop_event.set()
        self.stop_decoder_ffmpeg()

    def _wait(self, seconds: float) -> bool:
        """Sleep for ``seconds``, returning early (True) if stop() is called."""
        return self._stop_event.wait(seconds)

    # ------------------------------------------------------------------
    # ffmpeg process
    # ------------------------------------------------------------------
    def build_ffmpeg_command(self) -> List[str]:
        """ffmpeg command that reads the RTSP stream and writes raw bgr24 frames."""
        timeout_us = int(self.stall_timeout_ms * 1000)
        return [
            "ffmpeg",
            "-hide_banner",
            "-loglevel",
            "error",
            "-nostdin",
            "-rtsp_transport",
            self.transport,
            "-timeout",
            str(timeout_us),
            "-fflags",
            "nobuffer",
            "-flags",
            "low_delay",
            "-probesize",
            "32",
            "-analyzeduration",
            "0",
            "-i",
            self.url,
            "-an",
            "-vf",
            f"scale={self.input_width}:{self.input_height}",
            # Pass each decoded frame through once. For rawvideo ffmpeg
            # defaults to constant frame rate, which duplicates and drops
            # frames to fit the stream's jittery timestamps; the duplicates
            # overflow the frame queue and get dropped there.
            "-fps_mode",
            "passthrough",
            "-f",
            "rawvideo",
            "-pix_fmt",
            "bgr24",
            "pipe:1",
        ]

    def start_decoder_ffmpeg(self):
        """Start a fresh ffmpeg process, replacing any previous one."""
        self.stop_decoder_ffmpeg()
        cmd = self.build_ffmpeg_command()
        print(f"Stream {self.stream_id}: opening {self.url}")
        with self.lock:
            try:
                self.decoder_ffmpeg_process = subprocess.Popen(
                    cmd,
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                )
            except Exception as e:
                print(f"Stream {self.stream_id}: could not start ffmpeg: {e}")
                self.decoder_ffmpeg_process = None
                self.decoder_ffmpeg_alive = False
                raise
            self.decoder_ffmpeg_alive = True
            process = self.decoder_ffmpeg_process

        self._stderr_thread = threading.Thread(
            target=self._read_stderr,
            args=(process,),
            name=f"rtsp-stderr-{self.stream_id}",
            daemon=True,
        )
        self._stderr_thread.start()
        return process

    def stop_decoder_ffmpeg(self):
        """Terminate the ffmpeg process, killing it if it doesn't exit in time.

        ffmpeg reading from the network never exits on its own, so this
        terminates it rather than closing stdin like the encoder does.
        """
        with self.lock:
            process = self.decoder_ffmpeg_process
            self.decoder_ffmpeg_process = None
            self.decoder_ffmpeg_alive = False
        if process is None:
            return
        try:
            if process.poll() is None:
                process.terminate()
                try:
                    process.wait(timeout=2.0)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait(timeout=2.0)
        except Exception as e:
            print(f"Stream {self.stream_id}: error stopping ffmpeg: {e}")
        # Let the stderr reader log ffmpeg's last words (often the reason it
        # failed) before its pipe is closed under it.
        stderr_thread, self._stderr_thread = self._stderr_thread, None
        if (
            stderr_thread is not None
            and stderr_thread is not threading.current_thread()
        ):
            stderr_thread.join(timeout=STDERR_JOIN_TIMEOUT_S)
        for pipe in (process.stdout, process.stderr):
            try:
                if pipe:
                    pipe.close()
            except Exception:
                pass

    def _read_stderr(self, process):
        """Log ffmpeg's error output so its pipe never fills up and blocks ffmpeg."""
        try:
            for raw_line in iter(process.stderr.readline, b""):
                line = raw_line.decode("utf-8", errors="replace").rstrip()
                if line:
                    self.recent_stderr.append(line)
                    print(f"Stream {self.stream_id} ffmpeg: {line}", file=sys.stderr)
        except (ValueError, OSError):
            pass  # pipe closed by stop_decoder_ffmpeg

    def _watchdog(self, process, session_done: threading.Event, poll_s: float = 0.5):
        """Kill ffmpeg if no frame arrives for ``stall_timeout_ms`` plus a grace period.

        ffmpeg's own ``-timeout`` should end a dead stream, but a stream that
        connects and then sends nothing usable would otherwise block the
        decode loop forever.
        """
        stall_s = (self.stall_timeout_ms + WATCHDOG_GRACE_MS) / 1000.0
        while not session_done.wait(poll_s):
            if time.monotonic() - self.last_frame_time > stall_s:
                print(
                    f"Stream {self.stream_id}: no frames for {stall_s:.1f}s, "
                    "restarting ffmpeg",
                    file=sys.stderr,
                )
                try:
                    process.kill()
                except Exception:
                    pass
                return

    # ------------------------------------------------------------------
    # Decoding
    # ------------------------------------------------------------------
    def decode_frames(self, process) -> int:
        """Read frames until the stream ends. Returns how many were queued."""
        frames_processed = 0
        frame_errors = 0
        while self.running:
            frame_data = self._read_frame_data(process)
            if frame_data is None:
                break  # end of stream

            frame = self._parse_frame(frame_data)
            if frame is None:
                frame_errors += 1
                if frame_errors >= self.max_frame_errors:
                    print(
                        f"Too many consecutive frame errors for stream "
                        f"{self.stream_id}, reconnecting...",
                        file=sys.stderr,
                    )
                    break
                continue

            frame_errors = 0
            self.frame_counter += 1
            frames_processed += 1
            self.last_frame_time = time.monotonic()
            self.frame_queue.put((frame, self._create_frame_metadata()))
        return frames_processed

    def _read_frame_data(self, process) -> Optional[bytes]:
        """Read exactly one frame. Returns None at end of stream."""
        chunks = []
        remaining = self.frame_size
        while remaining > 0:
            chunk = process.stdout.read(remaining)
            if not chunk:
                break
            chunks.append(chunk)
            remaining -= len(chunk)
        if remaining == 0:
            return b"".join(chunks)
        received = self.frame_size - remaining
        if received:
            print(
                f"Stream {self.stream_id}: incomplete frame "
                f"({received}/{self.frame_size} bytes) at end of stream"
            )
        return None

    def _parse_frame(self, frame_data: bytes):
        try:
            frame = np.frombuffer(frame_data, dtype=np.uint8)
            frame = frame.reshape(
                (self.input_height, self.input_width, BYTES_PER_PIXEL)
            )
            return self.filter.apply(frame)
        except Exception as e:
            print(f"Failed to parse frame for stream {self.stream_id}: {e}")
            return None

    def _create_frame_metadata(self) -> FrameMetadata:
        return FrameMetadata(
            frame_id=self.frame_counter,
            timestamp_received=time.time(),
            camera_type=self.input_format,
            stream_id=self.stream_id,
            original_fps=self.input_fps,
            target_fps=self.output_fps,
            input_width=self.input_width,
            input_height=self.input_height,
            output_width=self.output_width,
            output_height=self.output_height,
        )

    # ------------------------------------------------------------------
    # Supervisor loop
    # ------------------------------------------------------------------
    def run_session(self) -> int:
        """Run ffmpeg once, from connecting until the stream ends.

        Returns the number of frames queued; 0 means the attempt failed.
        """
        session_done = threading.Event()
        try:
            process = self.start_decoder_ffmpeg()
            self.last_frame_time = time.monotonic()
            threading.Thread(
                target=self._watchdog,
                args=(process, session_done),
                name=f"rtsp-watchdog-{self.stream_id}",
                daemon=True,
            ).start()
            return self.decode_frames(process)
        except Exception as e:
            print(f"Error in RTSP receiver for stream {self.stream_id}: {e}")
            return 0
        finally:
            session_done.set()
            self.stop_decoder_ffmpeg()

    def receive_rtsp_stream(self):
        """Keep the stream connected until stop() is called."""
        print(f"Starting RTSP receiver for stream {self.stream_id} from {self.url}")
        base_delay = self.base_delay_ms / 1000.0
        max_delay = self.max_delay_ms / 1000.0
        consecutive_failures = 0
        current_delay = base_delay

        while self.running:
            frames = self.run_session()
            if not self.running:
                break

            if frames > 0:
                consecutive_failures = 0
                current_delay = base_delay
                print(f"Stream {self.stream_id}: stream ended, reconnecting...")
                if self._wait(base_delay):
                    break
                continue

            consecutive_failures += 1
            if self._handle_failure(consecutive_failures, current_delay):
                break
            if consecutive_failures >= self.max_consecutive_failures:
                consecutive_failures = 0
                current_delay = base_delay
            else:
                current_delay = min(current_delay * 2, max_delay)

    def _handle_failure(self, consecutive_failures: int, current_delay: float) -> bool:
        """Wait before reconnecting. Returns True if stop() was called meanwhile."""
        if consecutive_failures >= self.max_consecutive_failures:
            cooldown = self.extended_cooldown_ms / 1000.0
            print(
                f"Max consecutive failures reached for stream {self.stream_id}. "
                f"Entering extended cooldown ({cooldown}s)...",
                file=sys.stderr,
            )
            return self._wait(cooldown)

        jitter = random.uniform(0, 0.1 * current_delay)
        delay = min(current_delay + jitter, self.max_delay_ms / 1000.0)
        print(
            f"Reconnecting stream {self.stream_id} in {delay:.2f}s...",
            file=sys.stderr,
        )
        return self._wait(delay)
