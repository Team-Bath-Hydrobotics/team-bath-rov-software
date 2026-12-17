"""Tests for the video processor's config parsing."""

import json
import types
from pathlib import Path

import pytest
from video_processor import (
    parse_client_resilience_args,
    parse_config_args,
    parse_rtsp_args,
)

REPO_ROOT = Path(__file__).resolve().parents[2]
SHIPPED_CONFIGS = [
    REPO_ROOT / "video-processor" / "processor_config.json",
    REPO_ROOT / "config" / "local-video" / "processor.json",
]


def write_config(tmp_path, config):
    path = tmp_path / "config.json"
    path.write_text(json.dumps(config))
    return types.SimpleNamespace(config=str(path))


class TestClientResilience:
    def test_read_from_the_top_level_section(self, tmp_path):
        # Regression: this used to be read from network.client_resilience,
        # so the values in every shipped config were ignored.
        args = write_config(
            tmp_path,
            {"network": {}, "client_resilience": {"base_delay_ms": 123}},
        )
        _, _, resilience = parse_config_args(args)
        assert parse_client_resilience_args(resilience)["base_delay_ms"] == 123

    def test_falls_back_to_the_old_location_under_network(self, tmp_path):
        args = write_config(
            tmp_path, {"network": {"client_resilience": {"max_delay_ms": 456}}}
        )
        _, _, resilience = parse_config_args(args)
        assert parse_client_resilience_args(resilience)["max_delay_ms"] == 456

    def test_defaults(self):
        assert parse_client_resilience_args({}) == {
            "base_delay_ms": 500,
            "max_delay_ms": 30000,
            "max_consecutive_failures": 10,
            "extended_cooldown_ms": 60000,
            "max_frame_errors": 100,
            "stall_timeout_ms": 5000,
        }

    def test_no_config_file_gives_empty_sections(self):
        args = types.SimpleNamespace(config=None)
        assert parse_config_args(args) == ({}, {}, {})


class TestRtspArgs:
    def test_defaults_to_port_8554_over_udp(self):
        assert parse_rtsp_args({}) == (8554, "udp")

    def test_values_from_config(self):
        network = {"rtsp": {"port": 9554, "transport": "tcp"}}
        assert parse_rtsp_args(network) == (9554, "tcp")


@pytest.mark.parametrize("path", SHIPPED_CONFIGS, ids=lambda p: p.parent.name)
class TestShippedConfigs:
    def test_every_input_feed_names_its_rtsp_mount(self, path):
        config = json.loads(path.read_text())
        for feed in config["video_config"]["input_feeds"]:
            assert feed["feed_settings"].get("stream_path"), feed["id"]

    def test_every_input_feed_has_a_matching_output_feed(self, path):
        config = json.loads(path.read_text())
        inputs = {f["id"] for f in config["video_config"]["input_feeds"]}
        outputs = {f["id"] for f in config["video_config"]["output_feeds"]}
        assert inputs <= outputs

    def test_udp_output_does_not_use_the_rtsp_port(self, path):
        network = json.loads(path.read_text())["network"]
        rtsp_port, _ = parse_rtsp_args(network)
        assert network["output_base_video_port"] != rtsp_port

    def test_resilience_settings_are_picked_up(self, path):
        args = types.SimpleNamespace(config=str(path))
        _, _, resilience = parse_config_args(args)
        assert resilience, "client_resilience section not found"
