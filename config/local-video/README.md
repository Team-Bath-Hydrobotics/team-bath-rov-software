# Local video preset

Use this preset to try the camera dashboard without the ROV or prerecorded video
files. The packet simulator serves three generated cameras over RTSP, the same
way the ROV's Pi does (`csi_0`, `usb_0`, `usb_1`), at 640×480 and 30 fps. Each
shows its camera name and the time of day, so you can check which feed is which
and how much delay there is.
The processor uses a three-frame queue per feed and a 100 ms queue read timeout.
When a queue fills, the existing backpressure code discards queued frames to make
room for newer ones. These settings reduce the work and maximum queued frame
count for laptop development; they are not a measured end-to-end latency guarantee.

## Install

Install Python 3.11+, uv and FFmpeg, with `ffmpeg` available on your PATH. The
simulator also needs GStreamer, which runs on Linux and macOS, or in Ubuntu on
WSL on Windows; see the [packet simulator README](../../packet-simulator/README.md#install).
From the software repository root:

```sh
cd packet-simulator
uv sync --python 3.11
cd ../video-processor
uv sync --python 3.11
```

On Windows, set up the simulator in WSL instead (see the packet simulator
README). `scripts/windows_setup.ps1` does all of this.

Install the secondary UI dependencies using its README as well.

## Run

From the software repository root, start both video services and the secondary UI:

```sh
python scripts/run-all.py --exclude telemetry-processor
```

On Windows, `run-all.py` starts the simulator inside WSL (pass `--no-wsl` to
run it natively, which gives telemetry only).

Omit `--exclude telemetry-processor` to also start telemetry and its Docker broker.
The UI repository is expected alongside the software repository; use
`--web /path/to/team-bath-rov-secondary-ui` if it is elsewhere.
The local video configs are used by default, including with `--run` to select a
single service. Pass `--no-local-video` to use
`video-processor/processor_config.json` and `packet-simulator/src/video_config.json`
instead. This flag also works with `--run`.

Alternatively, start the services separately:

Start the simulator first. From the software repository root, in terminal 1
(on Windows, a WSL Ubuntu terminal, with `UV_PROJECT_ENVIRONMENT=.venv-wsl`
before `uv run`):

```sh
cd packet-simulator
uv run python src/packet_simulator.py --config ../config/local-video/simulator.json
```

From the software repository root, in terminal 2:

```sh
cd video-processor
uv run python src/video_processor.py --config ../config/local-video/processor.json
```

In terminal 3, from the secondary UI repository root:

```sh
npm run dev
```

Open <http://localhost:5173/copilot> and enable **Front Camera**, **Back Camera**
and **Down Camera**.
The UI's WebSocket base URL should be `ws://localhost:50000` (its default). It can
also be set with `VITE_WS_SERVER_URL=ws://localhost:50000` in the UI's `.env.local`;
restart Vite after changing environment variables. If you previously saved a
different URL in the UI's network settings, update it there as well.

| Connection | Address |
|---|---|
| Simulator → processor, feed 1 (`csi_0`) | `rtsp://127.0.0.1:8554/csi_0`, video as RTP over UDP |
| Simulator → processor, feed 2 (`usb_0`) | `rtsp://127.0.0.1:8554/usb_0`, video as RTP over UDP |
| Simulator → processor, feed 3 (`usb_1`) | `rtsp://127.0.0.1:8554/usb_1`, video as RTP over UDP |
| Processor → browser, front camera | `ws://localhost:50001` |
| Processor → browser, back camera | `ws://localhost:50002` |
| Processor → browser, down camera | `ws://localhost:50003` |

Only these three cameras have simulated streams. Stop each command with Ctrl+C.
Avoid running another simulator or processor on the same ports at the same time.

To check the simulator on its own: `ffplay -rtsp_transport udp rtsp://127.0.0.1:8554/usb_0`.

Video playback does not require MQTT or the telemetry processor. To display
telemetry, follow the existing broker and telemetry setup separately.

## Configuration choices

- `simulator.json` has the same shape as the Pi's `cameras.json`: the camera
  names are the RTSP mounts, and `streaming.port` is the RTSP port.
- `processor.json` reads each mount by its `stream_path` and matches input and
  output feeds by ID. Feed IDs `1`, `2` and `3` map to the UI camera IDs and
  WebSocket ports above.
- The two configs must agree on mount names, port and sizes;
  `packet-simulator/tests/test_packet_simulator_config.py` checks this.
- `target_ip` is empty to select WebSocket-only output. The current processor
  omits its optional UDP output when no target is configured.
- This preset is the default for `scripts/run-all.py`. Use `--no-local-video`
  to select the original service configs, or use the explicit `--config` commands
  above when starting the services separately.

The simulator and WebSocket relay currently bind listeners on all interfaces.
The addresses above describe clients running on the same machine; this preset
does not change the services' bind behavior.
