"""Display-only RAM preference shared by the controller and physical panel."""
import json
from pathlib import Path


PREFERENCE = Path("/var/lib/r1-web/memory.json")


def valid(record):
    if not isinstance(record, dict) or set(record) != {"nominal_memory_gib"}:
        return False
    value = record["nominal_memory_gib"]
    return value is None or (type(value) is int and 1 <= value <= 10000)


def override():
    """Missing preference inherits the site value. Explicit null selects auto."""
    try:
        with PREFERENCE.open("rb") as stream:
            raw = stream.read(257)
        if len(raw) <= 256:
            record = json.loads(raw)
            if valid(record):
                return record
    except (OSError, ValueError, RecursionError):
        pass
    return {}
