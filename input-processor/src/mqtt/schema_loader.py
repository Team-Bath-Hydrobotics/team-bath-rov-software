"""Schemas for the MQTT messages the Input Processor receives.

The Input Processor's own copy, as telemetry-processor has its own in its src/mqtt.
"""

import fnmatch
import json
from pathlib import Path


def _load_json(path):
    # Don't rely on the platform default encoding, which is cp1252 on Windows.
    with open(path, encoding="utf-8") as f:
        return json.load(f)


def load_schemas(log=print):
    """Tries to load all schemas from the schemas directory.

    log(text) is called for progress and errors, in place of print().
    """
    try:
        base = Path(__file__).parent / "schemas"
        log(f"Loading schemas from {base}")
        controller_input_schema = _load_json(base / "controller_input.schema.json")
        return {
            # Set by the web app, so it doesn't follow the hydrobotics/ pattern.
            "rov/controller/input": controller_input_schema,
        }
    except Exception as e:
        log(f"Error loading schemas: {e}")
        return None


def get_schema_for_topic(schemas, topic):
    """Retrieves the schema for a given topic using wildcard matching."""
    for pattern, schema in schemas.items():
        if fnmatch.fnmatch(topic, pattern.replace("+", "*")):
            return schema
    return None
