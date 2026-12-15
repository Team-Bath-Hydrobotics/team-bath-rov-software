# Input Processor

Takes the pilot's Controller Input from the web app and sends it to the Pi's code, every 20 ms.

The web app publishes its gamepad readings on the MQTT topic `rov/controller/input`. The Input Processor accepts them, converts them to the 14 values the Pi's code reads, and sends them as a 64-byte packet to the Pi over TCP. The Pi connects **to** the laptop: the Input Processor listens on `10.0.0.1:5005`.

If no input has been accepted for 0.5 s, it sends neutral instead (everything at rest), and keeps doing so for as long as the Pi is connected. Driving resumes as soon as a message is accepted.

## Start it before arming

Start the Input Processor (and check it says the Pi is connected) **before** anyone arms the ROV in the web app. `scripts/run-all.py` starts it with the other services, before the web app.

## Running

With everything else, from the repository root:

```bash
python scripts/run-all.py
python scripts/run-all.py --exclude input-processor   # without it
python scripts/run-all.py --run input-processor       # only it, and the MQTT broker
```

On its own, with the MQTT broker already running:

```bash
cd input-processor
uv run python src/input_processor.py --config src/config.json
```

`src/config.local.json` is for trying it without an ROV: it listens on `127.0.0.1` and allows test input (`source: "fake"`). The real Pi can't reach `127.0.0.1`, so that file can't drive the ROV. Never use test input with the ROV in the water.

Tests need no broker, Pi or Docker: `uv run pytest`.

## Settings

`src/config.json` works unchanged.

| Setting | Default | `.env` override |
|---|---|---|
| Broker host | `localhost` | `MQTT_BROKER_HOST` |
| Broker port | `8883` | `MQTT_BROKER_PORT` |
| Use TLS | yes | `MQTT_USE_TLS` |
| TLS certificate | `../mqtt/mkcert-rootCA.pem` | `MQTT_TLS_CA_CERTS` |
| Address the Pi connects to | `10.0.0.1` | none |
| Port the Pi connects to | `5005` | none |
| Allow test input | no | none |

The 20 ms sending period, the 0.5 s stop time, the deadzone and the topic are fixed in the code.

## What it prints

- **State changes**, one line each with the time and the reason: waiting for the broker, broker connected, waiting for the Pi, Pi connected, driving (with the session), stopped and why, another sender ignored, test input allowed.
- **A status line every 10 s**: broker, Pi, what it is doing, and messages received per second.
- **Every packet sent to the Pi while driving**, with the 14 values named. While stopped, only the first neutral packet.
- It never prints the messages it receives.

```
14:03:05.120  TO PI  LX +0.000 LY -0.420 RX +0.000 RY +0.000 LT +0.500 RT -1.000 LB 0 RB 0 DX 0 DY 0 A 0 B 0 X 0 Y 0
```

Printing is done on its own thread, so a terminal that stops reading (on Windows, selecting text pauses a program's output) does not stop the packets. If printing falls behind, packet lines are dropped; state changes never are. Under `run-all.py` the output goes to `logs/input-processor.log`, which is started afresh on every run (about 21 MB an hour while driving); add `--verbose` to see it in the terminal too.

## Ending

Ctrl+C (or a normal stop) sends one neutral packet, closes the Pi's connection and exits, within 2 s. If the program crashes or the laptop loses power, nothing is sent: the ESP32 stops the thrusters after 1000 ms.

## Known risks

Found while planning, accepted for now. In full: `.claude/report/input-processor-future-work.md` in the project's notes.

- **Anyone who can reach the MQTT broker can drive the ROV.** The broker accepts any client without a login, on every network the laptop joins (unless a firewall blocks it), and a message has nothing in it that proves it came from the web app. Keep the laptop on a network you trust.
- **Input that is steadily late still drives the ROV.** The 0.5 s rule stops the ROV when input stops arriving. If input keeps arriving but late (for example, the broker is flooded), nothing notices.
- **No start signal.** After a stop of 0.5 s or more, driving resumes as soon as fresh input arrives, without the pilot arming again. Starting or restarting the Input Processor while the pilot is armed with a stick held moves the ROV at once. So start it before arming.
- **Crash or power loss** sends no neutral packet; only the ESP32's 1000 ms timeout stops the thrusters.
- **After a stalled link recovers**, a short burst of old packets may reach the Pi.
- **Only one program can listen** on the Pi's port: not a second Input Processor, and not the Pi's `laptop_server.py`.
