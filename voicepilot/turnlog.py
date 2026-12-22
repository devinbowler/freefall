"""One line of JSON per turn: where the time went, in data\\turns.jsonl.

A turn is one decision by the model and what came of it. The ordinary log says the
same in prose; this is for adding up, and for comparing one version with another
(tests\\live_task.py). Times are in seconds.

Nothing the user said, nothing typed, no window titles and no control names are
written here: only which tools ran, how long each part took, and token counts.
"""
from __future__ import annotations

import json
import logging
import threading
import time
from pathlib import Path

from .config import DATA_DIR

log = logging.getLogger("voicepilot.turnlog")

PATH: Path = DATA_DIR / "turns.jsonl"      # (the benchmark points this at its own file)
MAX_BYTES = 5_000_000                      # then the file is set aside as turns.jsonl.1

_lock = threading.Lock()


def _tidy(value):
    if isinstance(value, float):
        return round(value, 3)
    if isinstance(value, dict):
        return {key: _tidy(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_tidy(item) for item in value]
    return value


def write(kind: str, **fields) -> None:
    """Add a line. Never raises: a full disk must not stop a task."""
    line = {"at": time.strftime("%Y-%m-%dT%H:%M:%S"), "kind": kind, **_tidy(fields)}
    try:
        with _lock:
            PATH.parent.mkdir(parents=True, exist_ok=True)
            if PATH.is_file() and PATH.stat().st_size > MAX_BYTES:
                PATH.replace(PATH.with_name(PATH.name + ".1"))
            with open(PATH, "a", encoding="utf-8") as out:
                out.write(json.dumps(line) + "\n")
    except (OSError, TypeError, ValueError) as err:
        log.debug("could not write the timing line: %s", err)
