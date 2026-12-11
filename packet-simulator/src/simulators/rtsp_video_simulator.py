"""Simulated ROV cameras, served over RTSP with GStreamer.

This mirrors the Pi's camera server (``HardwareVideoHandler`` in the
team-bath-rov-controls repo, formerly ``Cameras/camera_streamer.py``): one
RTSP server, one mount per camera (``rtsp://<host>:8554/<camera name>``),
and the same H.264 encoder and RTP settings. The only difference is the
source: each camera is a generated test pattern instead of a real device.

GStreamer's Python bindings (PyGObject) are imported only when the server
starts, so the rest of the packet simulator still runs on machines without
GStreamer, such as plain Windows. Run the video simulator on Linux, macOS or
WSL.
"""

import re
import threading
import time
from typing import Callable, Dict, Optional

DEFAULT_RTSP_PORT = 8554

# Encoder settings per camera type, copied from the Pi's pipelines.
ENCODER_SETTINGS = {
    "csi": {"key_int_max": 15, "bitrate": 4000},
    "usb": {"key_int_max": 30, "bitrate": 2000},
}

# Distinct patterns make the feeds easy to tell apart in the UI.
TEST_PATTERNS = ["ball", "smpte", "pinwheel", "spokes", "gradient", "colors"]

# The camera name is the mount path, and its prefix selects the camera type,
# as on the Pi ("csi_0", "usb_1").
CAMERA_NAME = re.compile(r"^(csi|usb)_[A-Za-z0-9_-]+$")

DEFAULT_CAMERAS = {
    "csi_0": {"width": 640, "height": 480, "framerate": 30},
    "usb_0": {"width": 640, "height": 480, "framerate": 30},
    "usb_1": {"width": 640, "height": 480, "framerate": 30},
}


def camera_type(name: str) -> str:
    return name.split("_")[0]


def validate_cameras(cameras: Dict[str, Dict]) -> Dict[str, Dict]:
    """Check the camera config and fill in defaults. Raises ValueError."""
    if not cameras:
        raise ValueError("No cameras configured")
    validated = {}
    for name, cfg in cameras.items():
        if not CAMERA_NAME.match(name):
            raise ValueError(
                f"Camera name {name!r} must look like 'csi_0' or 'usb_1': "
                "it is the RTSP mount path and its prefix is the camera type"
            )
        cfg = dict(cfg)
        if "type" in cfg and cfg["type"] != camera_type(name):
            raise ValueError(
                f"Camera {name!r} has type {cfg['type']!r} but its name says "
                f"{camera_type(name)!r}"
            )
        for key in ("width", "height", "framerate"):
            value = cfg.get(key)
            if not isinstance(value, int) or value <= 0:
                raise ValueError(f"Camera {name!r} needs a positive integer {key}")
        if cfg["width"] % 2 or cfg["height"] % 2:
            raise ValueError(
                f"Camera {name!r} width and height must be even for H.264 "
                f"(got {cfg['width']}x{cfg['height']})"
            )
        cfg.setdefault("type", camera_type(name))
        validated[name] = cfg
    return validated


def build_pipeline(name: str, cfg: Dict, pattern: str, overlay: bool = True) -> str:
    """GStreamer launch string for one simulated camera.

    Ends in the same ``x264enc ! rtph264pay`` settings as the Pi, so the
    video processor receives the same kind of stream.
    """
    encoder = dict(ENCODER_SETTINGS[camera_type(name)])
    encoder["key_int_max"] = cfg.get("key_int_max", encoder["key_int_max"])
    encoder["bitrate"] = cfg.get("bitrate", encoder["bitrate"])
    caps = (
        f"video/x-raw,width={cfg['width']},height={cfg['height']},"
        f"framerate={cfg['framerate']}/1"
    )
    elements = [f"videotestsrc pattern={pattern} is-live=true", caps]
    if overlay:
        # Camera name and wall-clock time, to check the feed mapping and the
        # end-to-end delay by eye.
        elements.append(
            f'clockoverlay text="{name}" time-format="%H:%M:%S" '
            'font-desc="Sans 20" halignment=left valignment=top'
        )
    elements += [
        "queue",
        "videoconvert",
        "queue",
        (
            "x264enc tune=zerolatency speed-preset=ultrafast "
            f"key-int-max={encoder['key_int_max']} bframes=0 "
            f"bitrate={encoder['bitrate']}"
        ),
        "rtph264pay name=pay0 pt=96 config-interval=1",
    ]
    return "( " + " ! ".join(elements) + " )"


def load_gstreamer():
    """Import GStreamer's Python bindings. Returns (Gst, GLib, GstRtspServer)."""
    try:
        import gi

        gi.require_version("Gst", "1.0")
        gi.require_version("GstRtspServer", "1.0")
        from gi.repository import GLib, Gst, GstRtspServer
    except (ImportError, ValueError) as e:
        raise RuntimeError(
            "GStreamer's Python bindings are not available, so the RTSP video "
            "simulator can't start. Run the simulator on Linux, macOS or WSL "
            "with GStreamer and gst-rtsp-server installed (see "
            f"packet-simulator/README.md). Details: {e}"
        ) from e
    Gst.init(None)
    return Gst, GLib, GstRtspServer


class RTSPVideoSimulator:
    """Serves each configured camera as ``rtsp://<host>:<port>/<camera name>``."""

    def __init__(
        self,
        cameras: Dict[str, Dict],
        port: int,
        running_flag: threading.Event,
        overlay: bool = True,
        gstreamer_loader: Callable = load_gstreamer,
    ):
        self.cameras = validate_cameras(cameras)
        self.port = port
        self.running = running_flag
        self.overlay = overlay
        self.gstreamer_loader = gstreamer_loader
        self.server = None
        self.thread: Optional[threading.Thread] = None
        self.ready = threading.Event()
        self.error: Optional[BaseException] = None

    @property
    def mounts(self) -> Dict[str, str]:
        """Mount path -> launch string, in config order."""
        return {
            f"/{name}": build_pipeline(
                name, cfg, TEST_PATTERNS[i % len(TEST_PATTERNS)], self.overlay
            )
            for i, (name, cfg) in enumerate(self.cameras.items())
        }

    def urls(self, host: str = "127.0.0.1") -> Dict[str, str]:
        return {name: f"rtsp://{host}:{self.port}/{name}" for name in self.cameras}

    def start(self, timeout: float = 10.0):
        """Start the server thread and wait until it is listening.

        Raises RuntimeError if the server can't start (no GStreamer, port in
        use).
        """
        self.thread = threading.Thread(
            target=self.run, name="rtsp-video-simulator", daemon=True
        )
        self.thread.start()
        if not self.ready.wait(timeout):
            raise RuntimeError("RTSP video simulator did not start in time")
        if self.error is not None:
            raise RuntimeError(str(self.error)) from self.error

    def run(self):
        """Build the server and serve until ``running_flag`` is cleared."""
        try:
            context = self._serve()
        except Exception as e:
            self.error = e
            self.ready.set()
            return
        self.ready.set()
        try:
            # Same loop as the Pi: iterate the GLib context until told to stop.
            while self.running.is_set():
                context.iteration(False)
                time.sleep(0.01)
        finally:
            print("RTSP video simulator stopped")

    def _serve(self):
        Gst, GLib, GstRtspServer = self.gstreamer_loader()
        self.server = GstRtspServer.RTSPServer()
        self.server.set_service(str(self.port))
        mounts = self.server.get_mount_points()

        for path, pipeline in self.mounts.items():
            factory = GstRtspServer.RTSPMediaFactory()
            factory.set_launch(pipeline)
            factory.set_shared(True)  # one pipeline shared by every client
            factory.set_eos_shutdown(False)
            factory.set_latency(100)
            factory.set_buffer_size(4096)
            mounts.add_factory(path, factory)
            print(f"[PIPELINE {path}] {pipeline}")

        if not self.server.attach(None):
            raise RuntimeError(
                f"Could not start the RTSP server on port {self.port}. "
                "Is something else (another simulator?) using it?"
            )
        for url in self.urls().values():
            print(f"RTSP stream ready: {url}")
        return GLib.MainContext.default()

    def stop(self):
        self.running.clear()
        if self.thread is not None and self.thread is not threading.current_thread():
            self.thread.join(timeout=5.0)
