"""``~/.memtomem/setup.json``: what setup left to finish, and what it changed.

``pending_model`` is written when a local embedding model could not be loaded
and the store was set up for keyword search instead; ``mm setup`` reads it to
turn semantic search on later. ``agents`` and ``created`` are the receipt
``mm setup --undo`` works from.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any


def setup_state_path() -> Path:
    return Path.home() / ".memtomem" / "setup.json"


def read_setup_state() -> dict[str, Any]:
    """The saved state, or an empty one when the file is absent or unusable."""
    try:
        data = json.loads(setup_state_path().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def update_setup_state(**values: Any) -> None:
    """Merge *values* into the file; ``None`` removes a key, and no keys the file."""
    from memtomem.context._atomic import atomic_write_text

    state = read_setup_state()
    for key, value in values.items():
        if value is None:
            state.pop(key, None)
        else:
            state[key] = value
    path = setup_state_path()
    if state:
        path.parent.mkdir(parents=True, exist_ok=True)
        atomic_write_text(path, json.dumps(state, indent=2) + "\n", mode=0o600)
    else:
        path.unlink(missing_ok=True)
