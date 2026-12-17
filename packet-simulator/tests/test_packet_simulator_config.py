"""Tests for the packet simulator's video config and wiring."""

import json
import threading
from pathlib import Path

import packet_simulator as ps
import pytest
from simulators.rtsp_video_simulator import (
    DEFAULT_CAMERAS,
    RTSPVideoSimulator,
    validate_cameras,
)

REPO_ROOT = Path(__file__).resolve().parents[2]

# (simulator config, the video processor config that reads from it)
CONFIG_PAIRS = [
    (
        REPO_ROOT / "config" / "local-video" / "simulator.json",
        REPO_ROOT / "config" / "local-video" / "processor.json",
    ),
    (
        REPO_ROOT / "packet-simulator" / "src" / "video_config.json",
        REPO_ROOT / "video-processor" / "processor_config.json",
    ),
]


def load(path):
    return json.loads(path.read_text())


class TestParseVideoArgs:
    def test_reads_cameras_port_and_overlay(self):
        cameras = {"usb_0": {"width": 320, "height": 240, "framerate": 15}}
        video_config = {
            "cameras": cameras,
            "streaming": {"port": 9554},
            "overlay": False,
        }
        assert ps.parse_video_args(video_config) == (cameras, 9554, False)

    def test_defaults_to_the_pis_three_mounts_on_8554(self):
        assert ps.parse_video_args({}) == (DEFAULT_CAMERAS, 8554, True)

    def test_old_mpegts_settings_are_ignored_with_a_warning(self, capsys):
        cameras, port, _ = ps.parse_video_args(
            {"feeds": [{"width": 640}], "input_file_dir": "videos/"}
        )
        assert cameras == DEFAULT_CAMERAS and port == 8554
        assert "ignored" in capsys.readouterr().out


class TestParseNetworkArgs:
    def test_reads_host_and_network_type(self):
        network = {"host_ip": "10.0.0.1", "output_network_type": "tcp"}
        assert ps.parse_network_args(network) == ("10.0.0.1", "tcp")

    def test_defaults(self):
        assert ps.parse_network_args({}) == ("127.0.0.1", "udp")


class DummyTelemetrySimulator:
    def __init__(self, *args, **kwargs):
        pass


@pytest.fixture
def no_telemetry(monkeypatch):
    """Keep PacketSimulator from creating telemetry sockets."""
    for name in (
        "FloatTelemetrySimulator",
        "ROVTelemetrySimulator",
        "StdoutSimulator",
    ):
        monkeypatch.setattr(ps, name, DummyTelemetrySimulator)


class TestPacketSimulatorVideo:
    def test_builds_an_rtsp_simulator_for_the_cameras(self, no_telemetry):
        cameras = {"usb_0": {"width": 320, "height": 240, "framerate": 15}}
        simulator = ps.PacketSimulator(
            video_cameras=cameras, rtsp_port=9554, video_overlay=False
        )
        video = simulator.video_simulator
        assert isinstance(video, RTSPVideoSimulator)
        assert list(video.cameras) == ["usb_0"]
        assert video.port == 9554
        assert video.overlay is False
        assert video.running is simulator.video_running

    def test_no_cameras_turns_video_off(self, no_telemetry):
        assert ps.PacketSimulator(video_cameras={}).video_simulator is None

    def test_video_running_flag_starts_set(self, no_telemetry):
        simulator = ps.PacketSimulator(video_cameras=DEFAULT_CAMERAS)
        assert isinstance(simulator.video_running, threading.Event)
        assert simulator.video_running.is_set()


@pytest.mark.parametrize(
    "simulator_path, processor_path",
    CONFIG_PAIRS,
    ids=lambda p: f"{p.parent.name}/{p.name}",
)
class TestShippedConfigsMatch:
    """The simulator must serve exactly what the processor asks for."""

    def test_simulator_cameras_are_valid(self, simulator_path, processor_path):
        cameras, _, _ = ps.parse_video_args(load(simulator_path)["video_config"])
        validate_cameras(cameras)

    def test_every_processor_feed_has_a_simulated_camera(
        self, simulator_path, processor_path
    ):
        cameras, _, _ = ps.parse_video_args(load(simulator_path)["video_config"])
        feeds = load(processor_path)["video_config"]["input_feeds"]
        for feed in feeds:
            assert feed["feed_settings"]["stream_path"] in cameras, feed["id"]

    def test_same_rtsp_port(self, simulator_path, processor_path):
        _, port, _ = ps.parse_video_args(load(simulator_path)["video_config"])
        processor_network = load(processor_path)["network"]
        assert processor_network.get("rtsp", {}).get("port", 8554) == port

    def test_same_frame_sizes(self, simulator_path, processor_path):
        cameras, _, _ = ps.parse_video_args(load(simulator_path)["video_config"])
        for feed in load(processor_path)["video_config"]["input_feeds"]:
            settings = feed["feed_settings"]
            camera = cameras[settings["stream_path"]]
            assert (settings["width"], settings["height"]) == (
                camera["width"],
                camera["height"],
            ), feed["id"]
