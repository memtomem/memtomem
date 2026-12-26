"""The first note setup writes when there is nothing to index yet."""

from __future__ import annotations

import importlib.metadata
from datetime import date
from pathlib import Path

FIRST_NOTE_NAME = "memtomem-installed.md"


def write_first_note(memory_dir: Path) -> Path | None:
    """Write a dated note saying memtomem was installed, unless one is there.

    It states only what happened, so an agent that finds it later is not told
    anything the user did not do. Returns the note, or ``None`` when the
    directory cannot take it.
    """
    note = memory_dir / FIRST_NOTE_NAME
    version = importlib.metadata.version("memtomem")
    text = (
        "# memtomem installed\n\n"
        f"memtomem {version} was installed on this computer on {date.today().isoformat()}.\n"
        "Its setup wrote this first note; you can delete it.\n"
    )
    try:
        memory_dir.mkdir(parents=True, exist_ok=True)
        with note.open("x", encoding="utf-8", newline="\n") as file:
            file.write(text)
    except FileExistsError:
        return note
    except OSError:
        return None
    return note
