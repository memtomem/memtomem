"""The first note setup writes when there is nothing to index yet."""

from __future__ import annotations

import importlib.metadata
from datetime import date
from pathlib import Path

FIRST_NOTE_NAME = "memtomem-installed.md"


def write_first_note(memory_dir: Path) -> Path | None:
    """Write a dated note saying memtomem was installed, unless this one is there.

    It states only what happened, so an agent that finds it later is not told
    anything the user did not do. Returns the note, or ``None`` when the
    directory cannot take it.
    """
    version = importlib.metadata.version("memtomem")
    text = (
        "# memtomem installed\n\n"
        f"memtomem {version} was installed on this computer on {date.today().isoformat()}.\n"
        "Its setup wrote this first note; you can delete it.\n"
    )
    stem, suffix = FIRST_NOTE_NAME.rsplit(".", 1)
    try:
        memory_dir.mkdir(parents=True, exist_ok=True)
        for n in range(1, 100):
            note = memory_dir / (f"{stem}-{n}.{suffix}" if n > 1 else FIRST_NOTE_NAME)
            try:
                with note.open("x", encoding="utf-8", newline="\n") as file:
                    file.write(text)
                return note
            except FileExistsError:
                # A file of that name that says something else, or nothing, is the user's.
                if note.read_bytes().startswith(text.splitlines()[0].encode()):
                    return note
    except OSError:
        pass
    return None
