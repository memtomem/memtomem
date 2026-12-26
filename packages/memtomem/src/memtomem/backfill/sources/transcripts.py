"""Read the files in which coding agents keep their sessions.

Each reader turns its agent's files into the same list of events; ``sessions`` decides what
is kept of them. Formats change without notice, so a record that does not look as expected
is skipped, never an error.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
from collections import Counter
from collections.abc import Callable, Iterable, Iterator
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal
from urllib.parse import quote, unquote, urlparse

from memtomem.backfill.tree import HistoryError, git

BROKEN = (OSError, ValueError, KeyError, TypeError, AttributeError, sqlite3.Error, RecursionError)


@dataclass(frozen=True)
class Event:
    role: Literal["user", "assistant", "tool"]
    text: str = ""
    when: float | None = None
    files: tuple[str, ...] = ()


@dataclass
class Session:
    agent: str
    id: str
    events: list[Event] = field(default_factory=list)
    fallback_time: float = 0.0


# ── Which folders are this repository ─────────────────────────────────


class Repository:
    """Knows whether a folder that a session recorded belongs to this repository."""

    def __init__(self, root: Path, home: Path) -> None:
        self.home = home.resolve()
        top = Path(_line(git(root, "rev-parse", "--show-toplevel")))
        tops = [top]
        with contextlib.suppress(HistoryError):
            for line in git(root, "worktree", "list", "--porcelain").split(b"\n"):
                if line.startswith(b"worktree "):
                    tops.append(Path(_line(line.removeprefix(b"worktree "))))
        self.top = top.resolve()
        self.tops = {t.resolve() for t in tops}
        #: As written too: an agent may have recorded the path before links were resolved.
        self.spellings = {str(p) for p in (*tops, *self.tops, root.absolute())}

    def holds(self, folder: object) -> bool:
        """The nearest repository above ``folder`` decides, so a clone inside is another one."""
        if not isinstance(folder, str) or not os.path.isabs(folder):
            return False
        path = Path(folder).resolve()
        for place in (path, *path.parents):
            if place in self.tops:
                # Under a home folder kept in Git, a folder that is gone could have been
                # any project.
                return path.exists() or not self.home.is_relative_to(place)
            if (place / ".git").exists():
                return False
        return False


def _line(raw: bytes) -> str:
    return os.fsdecode(raw).removesuffix("\n").removesuffix("\r")


# ── Reading ───────────────────────────────────────────────────────────


def _dict(value: object) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _list(value: object) -> list[Any]:
    return value if isinstance(value, list) else []


def _json(raw: object) -> dict[str, Any]:
    if not isinstance(raw, (str, bytes)):
        return {}
    try:
        return _dict(json.loads(raw if isinstance(raw, str) else raw.decode("utf-8", "replace")))
    except (ValueError, RecursionError):
        return {}


def _records(lines: Iterable[bytes]) -> Iterator[dict[str, Any]]:
    for line in lines:
        if record := _json(line):
            yield record


def _time(value: object) -> float | None:
    """Seconds, from ISO 8601 or from seconds or milliseconds since 1970."""
    if isinstance(value, str):
        try:
            moment = datetime.fromisoformat(value)
        except ValueError:
            return None
        return (moment if moment.tzinfo else moment.replace(tzinfo=UTC)).timestamp()
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        seconds = value / 1000 if value > 1e11 else float(value)
        return seconds if 0 < seconds < 1e10 else None
    return None


def _text(content: object, kinds: tuple[str, ...] = ("text",)) -> str:
    """The text of a string, of one part, or of a list of parts."""
    if isinstance(content, str):
        return content
    parts = content if isinstance(content, list) else [content]
    found = []
    for part in parts:
        if isinstance(part, str):
            found.append(part)
        elif isinstance(part, dict) and part.get("type", kinds[0]) in kinds:
            text = part.get("text")
            found.append(text if isinstance(text, str) and not part.get("thought") else "")
    return "\n".join(filter(None, found))


@contextlib.contextmanager
def _database(path: Path) -> Iterator[sqlite3.Connection]:
    """Open read-only. ``immutable`` keeps SQLite from adding its own files beside a
    database nobody has open; with a write-ahead log present, somebody may."""
    mode = "mode=ro" if path.with_name(f"{path.name}-wal").exists() else "mode=ro&immutable=1"
    connection = sqlite3.connect(f"file:{quote(path.as_posix())}?{mode}", uri=True, timeout=2)
    try:
        connection.text_factory = lambda raw: raw.decode("utf-8", "replace")
        yield connection
    finally:
        connection.close()


def _newest(paths: Iterable[Path]) -> list[Path]:
    dated = []
    for path in paths:
        with contextlib.suppress(OSError):
            dated.append((path.stat().st_mtime, path))
    return [p for _, p in sorted(dated, reverse=True)]


class Reader:
    """What the readers share: where to look, what belongs, and what could not be read."""

    def __init__(self, repository: Repository, home: Path, own: bool, skipped: Counter[str]):
        self.repository = repository
        self.home = home
        self._own = own
        self.skipped = skipped

    def folder(self, variable: str, *default: str) -> Path:
        """The agent's folder. Its variable counts only for the person's own home."""
        moved = os.environ.get(variable) if self._own and variable else None
        return Path(moved).expanduser() if moved else self.home.joinpath(*default)

    def broken(self, agent: str) -> None:
        self.skipped[f"session:{agent}_unreadable"] += 1


# ── Claude Code ───────────────────────────────────────────────────────


def _slug(path: str) -> str:
    return re.sub(r"[^A-Za-z0-9]", "-", path)


def _claude(reader: Reader) -> Iterator[Session]:
    projects = reader.folder("CLAUDE_CONFIG_DIR", ".claude") / "projects"
    # The folder name is the project's path with every sign flattened, so it can rule a
    # project out without opening it. The recorded ``cwd`` then decides.
    slugs = {_slug(s)[:200] for s in reader.repository.spellings}
    if not projects.is_dir():
        return
    for folder in sorted(projects.iterdir()):
        name = _slug(folder.name)
        if not any(name == s or name.startswith(f"{s}-") for s in slugs):
            continue
        for path in _newest(folder.glob("*.jsonl")):
            try:
                session = _claude_file(reader.repository, path)
            except BROKEN:
                reader.broken("claude")
                continue
            if session:
                yield session


def _claude_file(repository: Repository, path: Path) -> Session | None:
    session = Session("claude", path.stem, fallback_time=path.stat().st_mtime)
    ours: dict[str, bool] = {}
    with path.open("rb") as lines:
        for record in _records(lines):
            cwd = record.get("cwd")
            if not isinstance(cwd, str):
                continue
            if cwd not in ours:
                ours[cwd] = repository.holds(cwd)
                if not ours[cwd] and len(ours) == 1:
                    return None
            if ours[cwd] and not record.get("isSidechain"):
                session.events.extend(_claude_events(record))
    return session


def _claude_events(record: dict[str, Any]) -> Iterator[Event]:
    kind, when = record.get("type"), _time(record.get("timestamp"))
    origin = _dict(record.get("origin")).get("kind", "human")
    if origin != "human" or record.get("isMeta") or record.get("isCompactSummary"):
        return
    content = _dict(record.get("message")).get("content")
    if kind == "attachment":
        # What the person typed while the agent was working.
        note = _dict(record.get("attachment"))
        typed = note.get("commandMode", "prompt") == "prompt" and not note.get("isMeta")
        human = _dict(note.get("origin")).get("kind", "human") == "human"
        if note.get("type") == "queued_command" and typed and human:
            yield Event("user", _text(note.get("prompt")), when)
    elif kind == "user":
        if any(_dict(part).get("type") == "tool_result" for part in _list(content)):
            yield Event("tool", when=when)
        else:
            yield Event("user", _text(content), when)
    elif kind == "assistant" and not record.get("isApiErrorMessage"):
        for part in _list(content):
            if _dict(part).get("type") == "tool_use":
                edited = _dict(part.get("input")).get("file_path")
                writes = part.get("name") in ("Edit", "Write", "MultiEdit")
                files = (edited,) if writes and isinstance(edited, str) else ()
                yield Event("tool", when=when, files=files)
            elif _dict(part).get("type") == "text":
                yield Event("assistant", _text(part), when)


# ── Codex ─────────────────────────────────────────────────────────────

_CODEX_CWD = re.compile(r"<cwd>([^<\n]+)</cwd>|^Current working directory: (.+)$", re.MULTILINE)
_CODEX_HEAD_LINES = 50


def _codex(reader: Reader) -> Iterator[Session]:
    base = reader.folder("CODEX_HOME", ".codex")
    found = [p for d in ("sessions", "archived_sessions") for p in base.glob(f"{d}/**/rollout-*")]
    seen: set[str] = set()
    for path in _newest(p for p in found if p.name.endswith((".jsonl", ".jsonl.zst"))):
        name = path.name.removesuffix(".zst").removesuffix(".jsonl")
        if name in seen:
            continue
        seen.add(name)
        try:
            with _codex_lines(path) as lines:
                if lines is None:
                    reader.skipped["session:codex_compressed"] += 1
                    continue
                session = _codex_file(reader.repository, name, lines)
        except (*BROKEN, EOFError):
            reader.broken("codex")
            continue
        if session:
            session.fallback_time = path.stat().st_mtime
            yield session


@contextlib.contextmanager
def _codex_lines(path: Path) -> Iterator[Iterable[bytes] | None]:
    """Codex compresses sessions after a week, and Python before 3.14 cannot undo that."""
    if path.suffix != ".zst":
        with path.open("rb") as lines:
            yield lines
        return
    if sys.version_info >= (3, 14):
        from compression import zstd  # type: ignore[import-not-found,unused-ignore]

        with zstd.open(path, "rb") as lines:
            yield lines
        return
    tool = shutil.which("zstd")
    if tool is None:
        yield None
        return
    process = subprocess.Popen(
        [tool, "-dcq", "--", str(path)],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
    )
    with process:
        try:
            yield process.stdout
        finally:
            process.kill()


def _codex_file(repository: Repository, name: str, lines: Iterable[bytes]) -> Session | None:
    session = Session("codex", name[-36:])
    ours: bool | None = None
    held: list[Event] = []
    for number, record in enumerate(_records(lines)):
        # Before late 2025 a line was the payload itself.
        payload = _dict(record.get("payload")) or record
        kind = record.get("type")
        if kind == "session_meta" and "subagent" in str(payload.get("source")).lower():
            return None
        cwd = payload.get("cwd") if kind in ("session_meta", "turn_context") else None
        if payload.get("type") == "message":
            raw = _text(payload.get("content"), ("input_text", "output_text", "text"))
            if cwd is None and payload.get("role") == "user" and (m := _CODEX_CWD.search(raw)):
                cwd = m[1] or m[2]
        if isinstance(cwd, str):
            here = repository.holds(cwd)
            if ours is None and not here:
                return None
            ours = here
        elif ours is None and number > _CODEX_HEAD_LINES:
            return None
        if ours is False:
            continue
        target = held if ours is None else session.events
        target.extend(_codex_events(payload, _time(record.get("timestamp"))))
    session.events[:0] = held
    return session if ours is not None else None


def _codex_events(payload: dict[str, Any], when: float | None) -> Iterator[Event]:
    kind = str(payload.get("type"))
    if kind == "message":
        content = payload.get("content")
        if payload.get("role") == "user":
            for part in _list(content):
                # Each part is a text of its own: the person's, or one that Codex added.
                yield Event("user", _text(part, ("input_text", "text")), when)
        elif payload.get("role") == "assistant":
            yield Event("assistant", _text(content, ("output_text", "text")), when)
            if payload.get("phase") == "commentary":
                yield Event("tool", when=when)
    elif kind.endswith("_call"):
        yield Event("tool", when=when)


# ── Gemini CLI ────────────────────────────────────────────────────────


def _gemini(reader: Reader) -> Iterator[Session]:
    base = reader.folder("", ".gemini", "tmp")
    hashes = {hashlib.sha256(s.encode()).hexdigest() for s in reader.repository.spellings}
    if not base.is_dir():
        return
    for folder in sorted(base.iterdir()):
        owner = folder / ".project_root"
        try:
            known = owner.read_text("utf-8").strip() if owner.is_file() else None
        except (OSError, ValueError):
            continue
        if not (reader.repository.holds(known) if known else folder.name in hashes):
            continue
        for path in _newest(folder.glob("chats/*.json*")):
            try:
                session = _gemini_file(path)
            except BROKEN:
                reader.broken("gemini")
                continue
            if session:
                yield session


def _gemini_file(path: Path) -> Session | None:
    messages: dict[str, dict[str, Any]] = {}
    about: dict[str, Any] = {}

    def add(items: object) -> None:
        for item in _list(items):
            if isinstance(item, dict):
                messages[str(item.get("id", f"#{len(messages)}"))] = item

    if path.suffix == ".json":
        about = _json(path.read_bytes())
        add(about.get("messages"))
    elif path.suffix == ".jsonl":
        with path.open("rb") as lines:
            for record in _records(lines):
                change = _dict(record.get("$set"))
                patch = _dict(record.get("$patch"))
                if "$rewindTo" in record:
                    ids = list(messages)
                    back = record["$rewindTo"]
                    for gone in ids[ids.index(back) if back in ids else 0 :]:
                        del messages[gone]
                elif change:
                    about.update(change)
                    if "messages" in change:
                        messages.clear()
                        add(change["messages"])
                elif patch:
                    for gone in _list(patch.get("removeIds")):
                        messages.pop(str(gone), None)
                elif "type" in record:
                    add([record])
                else:
                    about.update(record)
    if about.get("kind") == "subagent":
        return None
    session = Session("gemini", str(about.get("sessionId") or path.stem))
    session.fallback_time = path.stat().st_mtime
    for message in messages.values():
        when = _time(message.get("timestamp"))
        if message.get("type") == "user":
            shown = message.get("displayContent") or message.get("content")
            session.events.append(Event("user", _text(shown), when))
        elif message.get("type") == "gemini":
            session.events.append(Event("assistant", _text(message.get("content")), when))
            if message.get("toolCalls"):
                session.events.append(Event("tool", when=when))
    return session


# ── OpenCode ──────────────────────────────────────────────────────────


def _opencode(reader: Reader) -> Iterator[Session]:
    base = reader.folder("XDG_DATA_HOME", ".local", "share") / "opencode"
    seen: set[str] = set()
    readers: list[tuple[Path, Callable[[Repository, Path], Iterator[Session]]]]
    readers = [(p, _opencode_database) for p in _newest(base.glob("opencode*.db"))]
    if (base / "storage").is_dir():
        readers.append((base / "storage", _opencode_files))
    for path, read in readers:
        try:
            for session in read(reader.repository, path):
                # An upgrade copies the older store and leaves it in place.
                if session.id not in seen:
                    seen.add(session.id)
                    yield session
        except BROKEN:
            reader.broken("opencode")


def _opencode_database(repository: Repository, path: Path) -> Iterator[Session]:
    with _database(path) as db:
        tables = {row[0] for row in db.execute("SELECT name FROM sqlite_master")}
        for prefix, table in (("session_", "session_v2"), ("", "session")):
            if not {table, f"{prefix}message", f"{prefix}part"} <= tables:
                continue
            rows = db.execute(f"SELECT id, directory, parent_id FROM {table}").fetchall()  # nosec
            for key, folder, parent in rows:
                if parent or not repository.holds(folder):
                    continue
                session = Session("opencode", str(key))
                if prefix:
                    _opencode_new(db, session)
                else:
                    _opencode_old(db, session)
                yield session


def _opencode_new(db: sqlite3.Connection, session: Session) -> None:
    parts: dict[str, list[dict[str, Any]]] = {}
    query = "SELECT message_id, type, data FROM session_part WHERE session_id = ? ORDER BY ordinal"
    for message, kind, data in db.execute(query, (session.id,)):
        parts.setdefault(message, []).append({**_json(data), "type": kind})
    query = (
        "SELECT id, type, data, time_created FROM session_message WHERE session_id = ? ORDER BY seq"
    )
    for message, kind, data, created in db.execute(query, (session.id,)):
        value, when = _json(data), _time(created)
        if kind == "user":
            session.events.append(Event("user", _text(value.get("text")), when))
        elif kind == "assistant":
            content = parts.get(message) or _list(value.get("content"))
            session.events.extend(_opencode_parts("assistant", content, when))


def _opencode_old(db: sqlite3.Connection, session: Session) -> None:
    parts: dict[str, list[dict[str, Any]]] = {}
    query = "SELECT message_id, data FROM part WHERE session_id = ? ORDER BY id"
    for message, data in db.execute(query, (session.id,)):
        parts.setdefault(message, []).append(_json(data))
    query = (
        "SELECT id, data, time_created FROM message WHERE session_id = ? ORDER BY time_created, id"
    )
    for message, data, created in db.execute(query, (session.id,)):
        role = _json(data).get("role")
        session.events.extend(_opencode_parts(role, parts.get(message, []), _time(created)))


def _opencode_files(repository: Repository, storage: Path) -> Iterator[Session]:
    for path in _newest(storage.glob("session/*/*.json")):
        about = _json(path.read_bytes())
        key = str(about.get("id") or path.stem)
        if about.get("parentID") or not repository.holds(about.get("directory")):
            continue
        session = Session("opencode", key, fallback_time=path.stat().st_mtime)
        for file in sorted((storage / "message" / key).glob("*.json")):
            message = _json(file.read_bytes())
            folder = storage / "part" / str(message.get("id") or file.stem)
            parts = [_json(p.read_bytes()) for p in sorted(folder.glob("*.json"))]
            when = _time(_dict(message.get("time")).get("created"))
            session.events.extend(_opencode_parts(message.get("role"), parts, when))
        yield session


def _opencode_parts(role: object, parts: Iterable[object], when: float | None) -> Iterator[Event]:
    for part in map(_dict, parts):
        if part.get("type") == "tool":
            yield Event("tool", when=when)
        elif part.get("type") == "text" and not part.get("synthetic") and not part.get("ignored"):
            if role == "user":
                yield Event("user", _text(part), when)
            elif role == "assistant":
                yield Event("assistant", _text(part), when)


# ── Cursor ────────────────────────────────────────────────────────────


def _cursor(reader: Reader) -> Iterator[Session]:
    for base in (
        reader.home / "Library" / "Application Support" / "Cursor" / "User",
        reader.folder("XDG_CONFIG_HOME", ".config") / "Cursor" / "User",
        reader.folder("APPDATA", "AppData", "Roaming") / "Cursor" / "User",
    ):
        store = base / "globalStorage" / "state.vscdb"
        if not store.is_file():
            continue
        workspaces = {
            p.parent.name: p.parent
            for p in sorted(base.glob("workspaceStorage/*/workspace.json"))
            if reader.repository.holds(_cursor_folder(p))
        }
        if not workspaces:
            continue
        try:
            with _database(store) as db:
                for key in _cursor_chats(db, workspaces):
                    if session := _cursor_session(db, key):
                        yield session
        except BROKEN:
            reader.broken("cursor")


def _cursor_folder(path: Path) -> str | None:
    try:
        url = urlparse(str(_json(path.read_bytes()).get("folder") or ""))
    except (OSError, ValueError):
        return None
    if url.scheme != "file" or url.netloc:
        return None
    folder = unquote(url.path)
    return folder[1:] if re.match(r"/[A-Za-z]:", folder) else folder


def _cursor_chats(db: sqlite3.Connection, workspaces: dict[str, Path]) -> list[str]:
    """The chats of these workspaces: listed in each one, or since 2026 in the shared store."""
    found: dict[str, None] = {}
    query = "SELECT value FROM ItemTable WHERE key = ?"
    for folder in workspaces.values():
        store = folder / "state.vscdb"
        with contextlib.suppress(sqlite3.Error, OSError):
            if store.is_file():
                with _database(store) as own:
                    for (value,) in own.execute(query, ("composer.composerData",)):
                        for chat in _list(_json(value).get("allComposers")):
                            found[str(_dict(chat).get("composerId"))] = None
    with contextlib.suppress(sqlite3.Error):
        for (value,) in db.execute(query, ("composer.composerHeaders",)):
            for chat in map(_dict, _list(_json(value).get("allComposers"))):
                if _dict(chat.get("workspaceIdentifier")).get("id") in workspaces:
                    found[str(chat.get("composerId"))] = None
    return list(found)


def _cursor_session(db: sqlite3.Connection, key: str) -> Session | None:
    query = "SELECT value FROM cursorDiskKV WHERE key = ?"

    def read(name: str) -> dict[str, Any]:
        row = db.execute(query, (name,)).fetchone()
        return _json(row[0]) if row else {}

    chat = read(f"composerData:{key}")
    if not chat:
        return None
    session = Session("cursor", key)
    session.fallback_time = _time(chat.get("lastUpdatedAt")) or _time(chat.get("createdAt")) or 0.0
    bubbles = _list(chat.get("conversation")) or [
        read(f"bubbleId:{key}:{_dict(head).get('bubbleId')}")
        for head in _list(chat.get("fullConversationHeadersOnly"))
    ]
    for bubble in map(_dict, bubbles):
        when, text = _time(bubble.get("createdAt")), _text(bubble.get("text"))
        if bubble.get("toolFormerData"):
            session.events.append(Event("tool", when=when))
        elif bubble.get("type") == 1:
            session.events.append(Event("user", text, when))
        elif bubble.get("type") == 2 and not bubble.get("thinking") and text:
            session.events.append(Event("assistant", text, when))
    return session


READERS = (_claude, _codex, _gemini, _opencode, _cursor)
