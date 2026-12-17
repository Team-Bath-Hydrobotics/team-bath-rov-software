# Overview
This project aims to provide a basic cli for decoding video data, providing basic pre-processing on it, such as meta-data extraction and filtering and then re-encoding it for other streams.

This project also aims to provide back-pressure resilience, through the use of queueing and dropping of frames. Along with allowing various filters to be applied on the input data.

### Download system level dependencies
brew install ffmpeg or your OS equivalent process (on Windows: `winget install Gyan.FFmpeg`)

## Running
Ensure you are in the src of the project
`cd video-processor`
Run
`uv sync --python 3.11` to install all dependencies
`uv run python src/video_processor.py --config processor_config.json` to run the video processor

`processor_config.json` reads the ROV's three cameras from the Pi (`10.0.0.2`).
For the simulated cameras on your own machine, use
`../config/local-video/processor.json` instead (see `config/local-video/README.md`).

The config should be in the form:
```
{
  "video_config": {
    "input_feeds": [
      {
        "id": "1",
        "feed_settings": {
          "stream_path": "csi_0",
          "width": 2028,
          "height": 1520,
          "fps": 30,
          "format": "mono"
        },
        "backpressure_queue_settings": {
          "max_queue_size": 10,
          "queue_timeout_ms": 500
        },
        "filter_settings":{
          "filters":[]
        }
      },
      {
        "id": "2",
        "feed_settings": {
          "stream_path": "usb_0",
          "width": 1920,
          "height": 1080,
          "fps": 30,
          "format": "mono"
        },
        "backpressure_queue_settings": {
          "max_queue_size": 10,
          "queue_timeout_ms": 500
        },
        "filter_settings":{
          "filters":[]
        }
      }
    ],
    "output_feeds": [
      {
        "id": "1",
        "feed_settings": { "width": 2028, "height": 1520, "fps": 30, "format": "mono" }
      },
      {
        "id": "2",
        "feed_settings": { "width": 1920, "height": 1080, "fps": 30, "format": "mono" }
      }
    ]
  },
  "network": {
    "host_ip": "10.0.0.2",
    "rtsp": {
      "port": 8554,
      "transport": "udp"
    },
    "target_ip": "127.0.0.1",
    "output_base_video_port": 9000,
    "output_network_type": "udp",
    "websocket_relay": {
      "enabled": true,
      "base_port": 50000
    }
  },
  "client_resilience": {
    "base_delay_ms": 500,
    "max_delay_ms": 30000,
    "max_consecutive_failures": 10,
    "extended_cooldown_ms": 60000,
    "max_frame_errors": 100,
    "stall_timeout_ms": 5000
  }
}
```

### Input: RTSP
Each input feed is read by an `RTSPClient` (`src/rtsp/rtsp_client.py`) from
`rtsp://<host_ip>:<rtsp.port>/<stream_path>`. The Pi's camera server and the
packet simulator both serve one mount per camera: `csi_0`, `usb_0`, `usb_1`.

- ffmpeg receives the H.264 video as RTP over UDP (`rtsp.transport`, default
  `udp`; `tcp` also works) and decodes it to frames scaled to the feed's
  `width`/`height`. Scaling matters because the Pi passes some USB cameras
  through at their own size.
- If the stream fails or stops sending frames for `stall_timeout_ms`, ffmpeg is
  restarted with exponential backoff (`client_resilience`). ffmpeg's error
  messages are printed prefixed with `Stream <id> ffmpeg:`.
- On Windows, the first run may trigger a firewall prompt for `ffmpeg.exe`,
  because the video arrives as incoming UDP. Allow it on private networks.

It will then apply back pressure resilience as configured, on a stream by stream basis as outlined in the config file.

### Output: MPEG-TS
The frames are re-encoded as MPEG-1 in MPEG-TS and sent over whatever output protocol is specified in the config, this must match all clients of this stream eg the UI. The UDP output goes to `target_ip:output_base_video_port + n`; leave `target_ip` empty to turn it off. Its default port is 9000, away from RTSP's 8554.

To connect to a browser based UI you must enable the websocket relay, as browsers cannot connect directly to UDP or TCP sockets for security reasons, to enable this set the following in the processor config file.
```
"network": {
    ... other network settings
    "websocket_relay": {
      "enabled": true,
      "base_port": Whatever base port you want
    }
  },
```


The UI's camera `n` connects to `ws://<host>:<base_port + n>`, so feed id `1`
is the Front camera on 50001, `2` the Back camera on 50002 and `3` the Down
camera on 50003.

To visualise the results you can then also run the pilot UI following the steps in the readme.

## Tests
```
uv run pytest
```
ffmpeg, threads and time are faked, so the tests need no network or video.
