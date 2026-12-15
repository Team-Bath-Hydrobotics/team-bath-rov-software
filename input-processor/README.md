# Input Processor

Receives the web app's Controller Input on `rov/controller/input` and sends the Pi's code the 14-value packet it reads, every 20 ms. With no input accepted for 0.5 s, it sends neutral.

```bash
uv run python src/input_processor.py --config src/config.json
```

`src/config.local.json` is for trying it without an ROV: it listens on `127.0.0.1` and allows test input.

The full README comes with Build 4.
