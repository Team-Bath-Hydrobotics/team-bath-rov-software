"""Unit tests for simulators.rtsp_video_simulator.

Most tests use a fake GStreamer, so they run anywhere, including Windows.
Tests marked ``needs_gstreamer`` use the real GStreamer and are skipped when
its Python bindings aren't installed (run them in WSL, Linux or macOS).
"""

import importlib.util
import socket
import sys
import threading

import pytest
from simulators import rtsp_video_simulator as rvs
from simulators.rtsp_video_simulator import (
    DEFAULT_CAMERAS,
    RTSPVideoSimulator,
    build_pipeline,
    validate_cameras,
)

needs_gstreamer = pytest.mark.skipif(
    importlib.util.find_spec("gi") is None,
    reason="GStreamer Python bindings not installed (run in WSL/Linux/macOS)",
)

CAMERA = {"width": 640, "height": 480, "framerate": 30}


# ----------------------------------------------------------------------
# Fake GStreamer
# ----------------------------------------------------------------------
class FakeFactory:
    def __init__(self):
        self.settings = {}

    def set_launch(self, launch):
        self.settings["launch"] = launch

    def set_shared(self, value):
        self.settings["shared"] = value

    def set_eos_shutdown(self, value):
        self.settings["eos_shutdown"] = value

    def set_latency(self, value):
        self.settings["latency"] = value

    def set_buffer_size(self, value):
        self.settings["buffer_size"] = value


class FakeMounts:
    def __init__(self):
        self.factories = {}

    def add_factory(self, path, factory):
        self.factories[path] = factory


class FakeServer:
    attach_result = 1

    def __init__(self):
        self.service = None
        self.mounts = FakeMounts()
        self.attached = False

    def set_service(self, service):
        self.service = service

    def get_mount_points(self):
        return self.mounts

    def attach(self, context):
        self.attached = True
        return FakeServer.attach_result


class FakeContext:
    """GLib main context that stops the simulator after a few iterations."""

    def __init__(self):
        self.iterations = 0
        self.stop_after = None
        self.flag = None

    def iteration(self, may_block):
        assert may_block is False  # must never block the stop check
        self.iterations += 1
        if self.stop_after is not None and self.iterations >= self.stop_after:
            self.flag.clear()


class FakeGStreamer:
    """Stands in for load_gstreamer(); records the server it builds."""

    def __init__(self):
        self.servers = []
        self.context = FakeContext()
        fake = self

        class RTSPServer(FakeServer):
            def __init__(self):
                super().__init__()
                fake.servers.append(self)

        class MainContext:
            @staticmethod
            def default():
                return fake.context

        self.GstRtspServer = type(
            "GstRtspServer",
            (),
            {"RTSPServer": RTSPServer, "RTSPMediaFactory": FakeFactory},
        )
        self.GLib = type("GLib", (), {"MainContext": MainContext})

    def __call__(self):
        return object(), self.GLib, self.GstRtspServer

    @property
    def server(self):
        return self.servers[0]


@pytest.fixture
def fake_gst(monkeypatch):
    FakeServer.attach_result = 1
    monkeypatch.setattr(rvs.time, "sleep", lambda seconds: None)
    return FakeGStreamer()


def make_simulator(fake_gst, cameras=None, port=8554, overlay=True, stop_after=3):
    flag = threading.Event()
    flag.set()
    fake_gst.context.flag = flag
    fake_gst.context.stop_after = stop_after
    return RTSPVideoSimulator(
        cameras if cameras is not None else DEFAULT_CAMERAS,
        port,
        flag,
        overlay=overlay,
        gstreamer_loader=fake_gst,
    )


# ----------------------------------------------------------------------
# Pipelines
# ----------------------------------------------------------------------
class TestBuildPipeline:
    def test_is_wrapped_in_brackets_for_the_rtsp_factory(self):
        pipeline = build_pipeline("usb_0", CAMERA, "ball")
        assert pipeline.startswith("( ") and pipeline.endswith(" )")

    def test_live_test_pattern_at_the_configured_size_and_rate(self):
        pipeline = build_pipeline("usb_0", CAMERA, "smpte")
        assert "videotestsrc pattern=smpte is-live=true" in pipeline
        assert "video/x-raw,width=640,height=480,framerate=30/1" in pipeline

    def test_ends_with_the_pis_rtp_payloader(self):
        pipeline = build_pipeline("usb_0", CAMERA, "ball")
        assert pipeline.endswith("! rtph264pay name=pay0 pt=96 config-interval=1 )")

    def test_csi_cameras_use_the_pis_csi_encoder_settings(self):
        pipeline = build_pipeline("csi_0", CAMERA, "ball")
        assert (
            "x264enc tune=zerolatency speed-preset=ultrafast "
            "key-int-max=15 bframes=0 bitrate=4000"
        ) in pipeline

    def test_usb_cameras_use_the_pis_usb_encoder_settings(self):
        pipeline = build_pipeline("usb_1", CAMERA, "ball")
        assert (
            "x264enc tune=zerolatency speed-preset=ultrafast "
            "key-int-max=30 bframes=0 bitrate=2000"
        ) in pipeline

    def test_encoder_settings_can_be_overridden(self):
        cfg = dict(CAMERA, key_int_max=10, bitrate=500)
        pipeline = build_pipeline("usb_0", cfg, "ball")
        assert "key-int-max=10" in pipeline and "bitrate=500" in pipeline

    def test_element_order_matches_the_pi(self):
        pipeline = build_pipeline("csi_0", CAMERA, "ball", overlay=False)
        names = [part.strip().split()[0] for part in pipeline[2:-2].split("!")]
        assert names == [
            "videotestsrc",
            "video/x-raw,width=640,height=480,framerate=30/1",
            "queue",
            "videoconvert",
            "queue",
            "x264enc",
            "rtph264pay",
        ]

    def test_overlay_shows_the_camera_name_and_clock(self):
        pipeline = build_pipeline("usb_1", CAMERA, "ball")
        assert 'clockoverlay text="usb_1"' in pipeline

    def test_overlay_can_be_turned_off(self):
        assert "overlay" not in build_pipeline("usb_1", CAMERA, "ball", overlay=False)


class TestValidateCameras:
    def test_accepts_the_default_cameras(self):
        assert list(validate_cameras(DEFAULT_CAMERAS)) == ["csi_0", "usb_0", "usb_1"]

    def test_fills_in_the_type_from_the_name(self):
        assert validate_cameras({"csi_0": CAMERA})["csi_0"]["type"] == "csi"

    def test_does_not_modify_the_callers_config(self):
        cameras = {"usb_0": dict(CAMERA)}
        validate_cameras(cameras)
        assert "type" not in cameras["usb_0"]

    @pytest.mark.parametrize(
        "name", ["cam0", "front", "usb", "usb_", "usb 0", "/usb_0"]
    )
    def test_rejects_names_that_are_not_pi_mounts(self, name):
        with pytest.raises(ValueError, match="must look like"):
            validate_cameras({name: CAMERA})

    def test_rejects_a_type_that_contradicts_the_name(self):
        with pytest.raises(ValueError, match="type 'csi'"):
            validate_cameras({"usb_0": dict(CAMERA, type="csi")})

    @pytest.mark.parametrize("key", ["width", "height", "framerate"])
    def test_requires_positive_integer_sizes(self, key):
        for bad in (None, 0, -1, "640", 30.5):
            cfg = dict(CAMERA)
            cfg[key] = bad
            with pytest.raises(ValueError, match=key):
                validate_cameras({"usb_0": cfg})

    def test_rejects_odd_sizes_that_h264_cannot_encode(self):
        with pytest.raises(ValueError, match="even"):
            validate_cameras({"usb_0": dict(CAMERA, width=641)})

    def test_rejects_no_cameras(self):
        with pytest.raises(ValueError, match="No cameras"):
            validate_cameras({})


# ----------------------------------------------------------------------
# The RTSP server, with fake GStreamer
# ----------------------------------------------------------------------
class TestRTSPVideoSimulator:
    def test_serves_on_the_configured_port(self, fake_gst):
        make_simulator(fake_gst, port=9554).run()
        assert fake_gst.server.service == "9554"
        assert fake_gst.server.attached

    def test_one_mount_per_camera_named_after_it(self, fake_gst):
        make_simulator(fake_gst).run()
        assert list(fake_gst.server.mounts.factories) == ["/csi_0", "/usb_0", "/usb_1"]

    def test_factories_use_the_pis_settings(self, fake_gst):
        make_simulator(fake_gst).run()
        for factory in fake_gst.server.mounts.factories.values():
            assert factory.settings["shared"] is True
            assert factory.settings["eos_shutdown"] is False
            assert factory.settings["latency"] == 100
            assert factory.settings["buffer_size"] == 4096

    def test_each_mount_streams_its_own_pipeline(self, fake_gst):
        simulator = make_simulator(fake_gst)
        simulator.run()
        factories = fake_gst.server.mounts.factories
        for path, pipeline in simulator.mounts.items():
            assert factories[path].settings["launch"] == pipeline

    def test_cameras_get_different_test_patterns(self, fake_gst):
        simulator = make_simulator(fake_gst)
        patterns = [
            p.split("pattern=")[1].split()[0] for p in simulator.mounts.values()
        ]
        assert len(set(patterns)) == len(patterns)

    def test_overlay_setting_reaches_the_pipelines(self, fake_gst):
        simulator = make_simulator(fake_gst, overlay=False)
        assert not any("overlay" in p for p in simulator.mounts.values())

    def test_urls(self, fake_gst):
        simulator = make_simulator(fake_gst, cameras={"usb_0": CAMERA}, port=9554)
        assert simulator.urls("10.0.0.2") == {"usb_0": "rtsp://10.0.0.2:9554/usb_0"}

    def test_serves_until_the_running_flag_is_cleared(self, fake_gst):
        make_simulator(fake_gst, stop_after=5).run()
        assert fake_gst.context.iterations == 5

    def test_start_returns_once_the_server_is_listening(self, fake_gst):
        simulator = make_simulator(fake_gst, stop_after=None)
        simulator.start(timeout=5)
        try:
            assert simulator.ready.is_set()
            assert simulator.thread.is_alive()
            assert simulator.thread.daemon
        finally:
            simulator.stop()
        assert not simulator.thread.is_alive()

    def test_stop_clears_the_running_flag(self, fake_gst):
        simulator = make_simulator(fake_gst, stop_after=None)
        simulator.start(timeout=5)
        simulator.stop()
        assert not simulator.running.is_set()

    def test_start_raises_if_the_port_is_taken(self, fake_gst):
        FakeServer.attach_result = 0  # GstRtspServer returns 0 on failure
        simulator = make_simulator(fake_gst)
        with pytest.raises(RuntimeError, match="port 8554"):
            simulator.start(timeout=5)

    def test_start_raises_if_gstreamer_is_missing(self, fake_gst):
        def missing():
            raise RuntimeError("GStreamer's Python bindings are not available")

        simulator = make_simulator(fake_gst)
        simulator.gstreamer_loader = missing
        with pytest.raises(RuntimeError, match="not available"):
            simulator.start(timeout=5)

    def test_bad_camera_config_is_rejected_up_front(self, fake_gst):
        with pytest.raises(ValueError):
            make_simulator(fake_gst, cameras={"front": CAMERA})


class TestLoadGstreamer:
    def test_missing_bindings_give_a_helpful_error(self, monkeypatch):
        monkeypatch.setitem(sys.modules, "gi", None)  # makes `import gi` fail
        with pytest.raises(RuntimeError, match="WSL"):
            rvs.load_gstreamer()


# ----------------------------------------------------------------------
# Real GStreamer (skipped without it)
# ----------------------------------------------------------------------
def free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@needs_gstreamer
class TestWithRealGstreamer:
    @pytest.mark.parametrize("name", ["csi_0", "usb_0"])
    @pytest.mark.parametrize("overlay", [True, False])
    def test_pipelines_are_valid_gstreamer(self, name, overlay):
        Gst, _, _ = rvs.load_gstreamer()
        launch = build_pipeline(name, CAMERA, "ball", overlay)[2:-2]
        pipeline = Gst.parse_launch(launch)  # raises on a syntax/element error
        assert pipeline.get_by_name("pay0") is not None

    def test_server_answers_rtsp_requests(self):
        port = free_port()
        flag = threading.Event()
        flag.set()
        simulator = RTSPVideoSimulator({"usb_0": CAMERA}, port, flag)
        simulator.start(timeout=10)
        try:
            with socket.create_connection(("127.0.0.1", port), timeout=5) as conn:
                conn.sendall(
                    f"DESCRIBE rtsp://127.0.0.1:{port}/usb_0 RTSP/1.0\r\n"
                    "CSeq: 1\r\nAccept: application/sdp\r\n\r\n".encode()
                )
                reply = conn.recv(4096).decode(errors="replace")
        finally:
            simulator.stop()
        assert reply.startswith("RTSP/1.0 200 OK"), reply
        assert "H264" in reply  # the SDP advertises H.264 video
