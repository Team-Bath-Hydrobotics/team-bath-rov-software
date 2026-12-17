# Overview
A command-line simulator for ROV telemetry and camera video, for working
without the ROV.

Video is served over **RTSP** by a GStreamer RTSP server that works like the
ROV's camera server on the Pi (`HardwareVideoHandler` in the
team-bath-rov-controls repo): one server on port 8554, one mount per camera
named after it (`rtsp://<host>:8554/csi_0`, `/usb_0`, `/usb_1`), and the same
H.264 encoder and RTP settings. Each camera is a generated test pattern with
the camera's name and the time of day drawn on it, so you can check which feed
is which and how much delay there is.

Telemetry is unchanged.

## Install

GStreamer's Python bindings (PyGObject) only work well on Linux and macOS, so
the video simulator runs there, or in Ubuntu on WSL on Windows. The telemetry
simulators run anywhere; without GStreamer the simulator prints why and
carries on without video.

### Linux (Ubuntu/Debian)
From the repository root:
```
bash scripts/gstreamer_setup.sh
```
This installs GStreamer, gst-rtsp-server and the headers PyGObject needs (the
same packages the Pi uses), installs uv if needed, and runs `uv sync` here.

### macOS
```
brew install gstreamer gobject-introspection cairo pkgconf
cd packet-simulator
uv sync --python 3.11
```
`scripts/mac_setup.sh` does this for you.

### Running on Windows (WSL)
1. In an administrator PowerShell, run `wsl --install -d Ubuntu`, reboot, and
   create your Linux user when Ubuntu opens.
2. Turn on mirrored networking, so the video (RTP over UDP) from WSL reaches
   the video processor on Windows. Put this in `%UserProfile%\.wslconfig`, then
   run `wsl --shutdown`:
   ```ini
   [wsl2]
   networkingMode=mirrored
   ```
3. In Ubuntu, from the repository (e.g. `/mnt/c/Users/<you>/.../team-bath-rov-software`):
   ```
   sudo bash scripts/gstreamer_setup.sh --packages
   UV_PROJECT_ENVIRONMENT=.venv-wsl bash scripts/gstreamer_setup.sh --python-env
   ```
   `.venv-wsl` keeps WSL's virtualenv separate from the Windows `.venv`, so the
   two don't overwrite each other.

`scripts/windows_setup.ps1` does steps 2 and 3 when WSL is installed, and
`scripts/run-all.py` starts the simulator in WSL automatically on Windows.

## Running
From `packet-simulator/`:
```
uv run python src/packet_simulator.py --config src/video_config.json
```
In WSL, prefix it with `UV_PROJECT_ENVIRONMENT=.venv-wsl`.

`src/video_config.json` streams the Pi's three cameras at full size.
`../config/local-video/simulator.json` streams them at 640×480, which is
lighter on a laptop; `run-all.py` uses it by default.

Check a stream with `ffprobe -rtsp_transport udp rtsp://127.0.0.1:8554/usb_0`,
or watch it with `ffplay -rtsp_transport udp rtsp://127.0.0.1:8554/usb_0`.

## Config
The video part has the same shape as the Pi's `cameras.json`:

```json
{
  "video_config": {
    "cameras": {
      "csi_0": { "type": "csi", "width": 640, "height": 480, "framerate": 30 },
      "usb_0": { "type": "usb", "width": 640, "height": 480, "framerate": 30 },
      "usb_1": { "type": "usb", "width": 640, "height": 480, "framerate": 30 }
    },
    "streaming": { "port": 8554 },
    "overlay": true
  },
  "network": {
    "host_ip": "127.0.0.1",
    "output_network_type": "tcp"
  }
}
```

- **Camera names** are the RTSP mount paths. They must start with `csi_` or
  `usb_`, which picks the Pi's encoder settings for that camera type (`csi`:
  keyframe every 15 frames, 4000 kbit/s; `usb`: every 30, 2000 kbit/s).
  `key_int_max` and `bitrate` can be set per camera to override them.
- Width and height must be even (H.264 needs it).
- `overlay: false` turns off the camera name and clock.
- Each camera name must match a `stream_path` in the video processor's config,
  and the sizes should match too. `tests/test_packet_simulator_config.py`
  checks this for the shipped configs.
- `network` is used by the telemetry simulators only.

Not supported yet: streaming video files instead of test patterns, and the old
simulator's side-by-side stereo feeds.

## Tests
```
uv run pytest
```
Most tests use a fake GStreamer and run anywhere. The tests in
`TestWithRealGstreamer` use the real one (each pipeline is valid; the server
answers RTSP requests) and are skipped where it isn't installed, so run the
suite in WSL/Linux/macOS too.

To visualise the results, run the video processor and the pilot UI as well;
see `config/local-video/README.md`.
