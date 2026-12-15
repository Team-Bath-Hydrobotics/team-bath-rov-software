import fnmatch
import json
from pathlib import Path


def _load_json(path):
    # Schemas are UTF-8 (units like "m/s²"); don't rely on the platform default
    # encoding, which is cp1252 on Windows.
    with open(path, encoding="utf-8") as f:
        return json.load(f)


def load_schemas(log=print):
    """Tries to load all schemas from the schemas directory.

    log(text) is called for progress and errors, in place of print().
    """
    try:
        base = Path(__file__).parent / "schemas"
        log(f"Loading schemas from {base}")
        video_frame_schema = _load_json(base / "video_frame.schema.json")
        rov_telemetry_schema = _load_json(base / "rov_telemetry.schema.json")
        rov_command_schema = _load_json(base / "rov_command.schema.json")
        float_telemetry_schema = _load_json(base / "float_telemetry.schema.json")
        controller_input_schema = _load_json(base / "controller_input.schema.json")
        status_schema = _load_json(base / "project_status.schema.json")
        return {
            "hydrobotics/video/+/frame": video_frame_schema,
            "hydrobotics/rov/+/telemetry": rov_telemetry_schema,
            "hydrobotics/rov/+/command": rov_command_schema,
            "hydrobotics/float/+/telemetry": float_telemetry_schema,
            # Set by the web app, so it doesn't follow the hydrobotics/ pattern.
            "rov/controller/input": controller_input_schema,
            "hydrobotics/project/video_processor/status": status_schema,
            "hydrobotics/project/pre_processor/status": status_schema,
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


def init_state_from_schema(schema: dict) -> dict:
    state = {}
    for key, prop in schema.get("properties", {}).items():
        if prop["type"] == "object" and "properties" in prop:
            if "value" in prop["properties"] and "unit" in prop["properties"]:
                unit = (
                    prop["properties"]["unit"].get("const")
                    or prop["properties"]["unit"].get("enum", [None])[0]
                )
                state[key] = {"value": None, "unit": unit}
            else:
                state[key] = init_state_from_schema(prop)
        else:
            state[key] = None
    return state
