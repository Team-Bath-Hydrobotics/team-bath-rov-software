import argparse
import sys
import threading
import time

from simulators.float_telemetry_simulator import FloatTelemetrySimulator
from simulators.rov_telemetry_simulator import ROVTelemetrySimulator
from simulators.rtsp_video_simulator import (
    DEFAULT_CAMERAS,
    DEFAULT_RTSP_PORT,
    RTSPVideoSimulator,
)
from simulators.std_out_simulator import StdoutSimulator

from common.network.network_type import NetworkEnum


class PacketSimulator:
    def __init__(
        self,
        target_ip="127.0.0.1",
        video_cameras=None,
        rtsp_port=DEFAULT_RTSP_PORT,
        output_network_type="None",
        video_overlay=True,
    ):
        """Initialize the Packet Simulator.

        ``video_cameras`` maps camera name (the RTSP mount, e.g. "usb_0") to
        its settings. An empty dict turns the video simulator off.
        """
        self.target_ip = target_ip
        self.running = False
        self.video_cameras = video_cameras if video_cameras is not None else {}
        self.rtsp_port = rtsp_port
        self.output_network_type = output_network_type

        if self.output_network_type != NetworkEnum.NONE:
            SystemError(f"Unsupported output network type: {self.output_network_type}")
        # Create and set threading events for each simulator
        self.float_running = threading.Event()
        self.rov_running = threading.Event()
        self.video_running = threading.Event()
        self.stdout_running = threading.Event()

        # Set all events to True initially
        self.float_running.set()
        self.rov_running.set()
        self.video_running.set()
        self.stdout_running.set()

        self.float_ports = {
            "float_data": 52625,
        }

        self.rov_ports = {
            "data": 52525,
            "control": 52526,
        }

        self.stdout_ports = {
            "stdout": 52535,
        }

        self.ports = {**self.float_ports, **self.rov_ports, **self.stdout_ports}
        # Pass the shared threading events to simulators
        self.float_simulator = FloatTelemetrySimulator(
            self.float_ports, self.float_running, self.output_network_type, frequency=20
        )
        self.video_simulator = (
            RTSPVideoSimulator(
                self.video_cameras,
                self.rtsp_port,
                self.video_running,
                overlay=video_overlay,
            )
            if self.video_cameras
            else None
        )
        self.rov_simulator = ROVTelemetrySimulator(
            self.rov_ports,
            self.output_network_type,
            frequency=20,
            controller_frequency=10,
        )
        self.stdout_simulator = StdoutSimulator(
            self.stdout_ports,
            self.stdout_running,
            self.output_network_type,
            frequency=1,
        )

    def start(self):
        """Start all simulation threads"""
        print("Starting telemetry and video simulator...")
        self.running = True

        threads = []

        # Start telemetry threads
        print("Starting float telemetry simulator...")
        threads.append(threading.Thread(target=self.float_simulator.start))

        print("Starting ROV telemetry simulator...")
        threads.append(threading.Thread(target=self.rov_simulator.start))

        print("Starting stdout simulator...")
        threads.append(threading.Thread(target=self.stdout_simulator.start))

        # Start all threads
        for thread in threads:
            thread.daemon = True
            thread.start()

        # Start the RTSP video server (it runs its own thread)
        if self.video_simulator is not None:
            print("Starting RTSP video simulator...")
            try:
                self.video_simulator.start()
            except RuntimeError as e:
                print(f"Error: {e}", file=sys.stderr)
                print("Continuing without video.", file=sys.stderr)
                self.video_simulator = None
        else:
            print("No cameras configured; video simulator is off.")

        print("All simulator threads started!")
        print(f"Telemetry data: port {self.ports['data']}")
        print(f"Float data: port {self.ports['float_data']}")
        print(f"Stdout data: port {self.ports['stdout']}")
        print(f"Controller input: port {self.ports['control']}")

        if self.video_simulator is not None:
            for name, url in self.video_simulator.urls().items():
                cfg = self.video_simulator.cameras[name]
                print(
                    f"Video {name}: {url} "
                    f"({cfg['width']}x{cfg['height']} @ {cfg['framerate']}fps, "
                    "generated pattern)"
                )
            print("\nSimulator ready! Video streams are waiting for RTSP clients...")
        print(
            "Start the video processor to connect to the feeds and the telemetry processor to connect to the telemetry ports."
        )

        try:
            while True:
                time.sleep(1)
                # Check the video server thread is still alive
                if self.video_simulator is not None and self.video_simulator.thread:
                    if not self.video_simulator.thread.is_alive():
                        print("Warning: RTSP video simulator thread has stopped!")
                if hasattr(self.rov_simulator, "thread"):
                    if not self.rov_simulator.thread.is_alive():
                        print("Warning: ROV telemetry simulator thread has stopped!")
                if hasattr(self.float_simulator, "thread"):
                    if not self.float_simulator.thread.is_alive():
                        print("Warning: Float telemetry simulator thread has stopped!")
                if hasattr(self.stdout_simulator, "thread"):
                    if not self.stdout_simulator.thread.is_alive():
                        print("Warning: Stdout simulator thread has stopped!")

        except KeyboardInterrupt:
            print("\nShutting down simulator...")
            self.running = False

            # Clear all threading events to stop simulators
            self.float_running.clear()
            self.rov_running.clear()
            self.video_running.clear()
            self.stdout_running.clear()

            if self.video_simulator is not None:
                self.video_simulator.stop()

            time.sleep(2)
            print("Simulator stopped.")


def parse_config_args(arg):
    if arg.config:
        import json

        with open(arg.config, "r") as f:
            config = json.load(f)
        video_config = config.get("video_config", {})
        network_config = config.get("network", {})
    else:
        print("No configuration file provided, using default settings.")
        video_config = {}
        network_config = {}
    return video_config, network_config


def parse_video_args(video_config):
    """Camera settings, RTSP port and overlay flag from the video config.

    Shaped like the Pi's cameras.json: ``cameras`` maps camera name (the RTSP
    mount) to width/height/framerate, and ``streaming.port`` is the RTSP port.
    """
    cameras = video_config.get("cameras", DEFAULT_CAMERAS)
    port = video_config.get("streaming", {}).get("port", DEFAULT_RTSP_PORT)
    overlay = video_config.get("overlay", True)
    if "feeds" in video_config or "input_file_dir" in video_config:
        print(
            "Warning: video_config.feeds and input_file_dir are from the old "
            "MPEG-TS simulator and are ignored; use video_config.cameras."
        )
    return cameras, port, overlay


def parse_network_args(network_config):
    host_ip = network_config.get("host_ip", "127.0.0.1")
    output_network_type = network_config.get("output_network_type", "udp")
    return host_ip, output_network_type


def main():
    parser = argparse.ArgumentParser(description="ROV Telemetry and Video Simulator")
    parser.add_argument("--config", type=str, help="JSON file simulator configurations")

    args = parser.parse_args()
    video_config, network_config = parse_config_args(args)
    cameras, rtsp_port, overlay = parse_video_args(video_config)
    host_ip, output_network_type = parse_network_args(network_config)

    simulator = PacketSimulator(
        target_ip=host_ip,
        video_cameras=cameras,
        rtsp_port=rtsp_port,
        output_network_type=output_network_type,
        video_overlay=overlay,
    )
    simulator.start()


if __name__ == "__main__":
    main()
