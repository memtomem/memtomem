#!/usr/bin/env python3
"""Continuity bookkeeping for a serial novel drafted by a scheduled agent.

The novel folder is the source of truth. Approved episodes live in ``canon/``;
the only memory an LLM writes is one validated JSON record per approved
episode (``memory/records``). Character cards, the thread ledger and the
rendered records are caches rebuilt deterministically from those records, and
a memtomem store private to the novel (``.index/``) indexes canon and the
rendered records for recall.

Each ``next`` run prints exactly one task for the agent (ERROR, EXTRACT, DRAFT)
or a no-op wake gate for the Hermes cron pre-run script. Bookkeeping that must
not be left to a model -- numbering, moves, validation, budgets -- happens here.

Standard library only, Python 3.11+ (``tomllib``), POSIX only (``fcntl``).
"""

from __future__ import annotations

import argparse
import contextlib
import copy
import dataclasses
import datetime as dt
import errno
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import shlex
import shutil
import subprocess
import sys
import time
import tomllib
import traceback
import unicodedata
import uuid
from typing import Any, Iterator

KIT_VERSION = "0.1.0"
RENDER_VERSION = "2"
RECORD_SCHEMA = 1

ID_RE = re.compile(r"[a-z][a-z0-9_-]{0,31}")
EPISODE_RE = re.compile(r"ep-(\d{1,6})\.md")
NOTES_RE = re.compile(r"ep-(\d{1,6})\.notes\.md")
RECORD_RE = re.compile(r"ep-(\d{1,6})\.json")
SCENE_RE = re.compile(r"scene-(\d{1,3})\.md")
RUN_ID_RE = re.compile(r"[0-9]{8}T[0-9]{6}-[0-9a-f]{6}")
GATE_LINE = '{"wakeAgent": false}'
STATUSES = ("alive", "dead", "missing", "unknown")
FACT_MODES = ("fact", "belief", "claim")
THREAD_OPS = ("open", "advance", "resolve")
READER = "reader"

STATUS_KO = {"alive": "생존", "dead": "사망", "missing": "실종", "unknown": "미상"}
MODE_KO = {"fact": "사실", "belief": "믿음", "claim": "주장"}
OP_KO = {"open": "열림", "advance": "진전", "resolve": "닫힘"}

DEFAULTS: dict[str, Any] = {
    "novel": {"slug": "", "title": ""},
    "numbering": {"width": 4},
    "draft": {
        "min_chars": 3000,
        "max_chars": 9000,
        "length_hint": "4,000~5,000자",
        "scene_changes": 2,
    },
    "pack": {
        "max_chars": 16000,
        "recent": 5,
        "budget": {
            "task": 1600,
            "bible": 3500,
            "next": 600,
            "loglines": 1500,
            "recent": 2200,
            "tail": 1200,
            "threads": 1000,
            "cast": 1800,
            "recall": 1200,
        },
    },
    "extract": {"max_attempts": 3},
    "index": {
        "mm_command": ["mm"],
        "model_cache": "",
        "recall_top_k": 100,
        "recall_episodes": 3,
        "query_tail_chars": 500,
    },
    "work": {"stale_hours": 24},
}

LOCK_TIMEOUT_S = 60.0
MM_TIMEOUT_S = 900


class KitError(Exception):
    """A refusal or validation failure the caller should see verbatim."""


class InvariantError(KitError):
    """The novel folder is in a state no command should build on."""


# ---------------------------------------------------------------------------
# Small helpers
# ---------------------------------------------------------------------------


def nfc(text: str) -> str:
    return unicodedata.normalize("NFC", text)


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def sha256_file(path: Path) -> str:
    return sha256_bytes(path.read_bytes())


def now_utc() -> dt.datetime:
    return dt.datetime.now(dt.timezone.utc)


def iso(moment: dt.datetime | None = None) -> str:
    return (moment or now_utc()).isoformat(timespec="seconds")


def stamp() -> str:
    return now_utc().strftime("%Y%m%dT%H%M%S")


def fence_safe(text: str) -> str:
    """Hermes wraps script output in a ``` fence; a fence inside would close it."""
    return text.replace("```", "'''")


def atomic_write(path: Path, text: str, mode: int | None = None) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{uuid.uuid4().hex[:8]}.tmp")
    try:
        with open(tmp, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        if mode is not None:
            os.chmod(tmp, mode)
        os.replace(tmp, path)
    finally:
        if tmp.exists():
            tmp.unlink()


def atomic_write_bytes(path: Path, data: bytes, mode: int = 0o644) -> None:
    """Replace *path* (never write through it, even when it is a symlink) with *data*."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{uuid.uuid4().hex[:8]}.tmp")
    try:
        tmp.write_bytes(data)
        os.chmod(tmp, mode)
        os.replace(tmp, path)
    finally:
        if tmp.exists():
            tmp.unlink()


def read_text(path: Path) -> str:
    return path.read_text(encoding="utf-8")


def deep_merge(base: dict[str, Any], override: dict[str, Any]) -> dict[str, Any]:
    merged = dict(base)
    for key, value in override.items():
        if isinstance(value, dict) and isinstance(merged.get(key), dict):
            merged[key] = deep_merge(merged[key], value)
        else:
            merged[key] = value
    return merged


def episode_name(number: int, width: int) -> str:
    return f"ep-{number:0{width}d}"


def clip_lines(lines: list[str], budget: int) -> tuple[list[str], int]:
    """Keep whole lines from the start within *budget* chars; report how many dropped."""
    kept: list[str] = []
    used = 0
    for line in lines:
        cost = len(line) + 1
        if used + cost > budget:
            break
        kept.append(line)
        used += cost
    return kept, len(lines) - len(kept)


def keep_last_lines(lines: list[str], budget: int) -> tuple[list[str], int]:
    """Keep whole lines from the end within *budget* chars; report how many dropped."""
    kept: list[str] = []
    used = 0
    for line in reversed(lines):
        cost = len(line) + 1
        if used + cost > budget:
            break
        kept.append(line)
        used += cost
    kept.reverse()
    return kept, len(lines) - len(kept)


def tail_paragraphs(text: str, budget: int) -> str:
    """The last whole paragraphs that fit; a single oversized one is cut at a sentence."""
    paragraphs = [p.strip() for p in re.split(r"\n\s*\n|\n", text) if p.strip()]
    paragraphs = [p for p in paragraphs if not p.startswith("# ")]
    kept, _ = keep_last_lines(paragraphs, budget)
    if kept or not paragraphs:
        return "\n\n".join(kept)
    last = paragraphs[-1][-budget:]
    cut = re.search(r"(?<=[.!?。…])\s+|(?<=다\.)\s*", last)
    return last[cut.end() :] if cut else last


def bigrams(text: str) -> set[str]:
    squashed = re.sub(r"\s+", " ", nfc(text))
    return {squashed[i : i + 2] for i in range(len(squashed) - 1) if " " not in squashed[i : i + 2]}


# ---------------------------------------------------------------------------
# Novel folder
# ---------------------------------------------------------------------------


@dataclasses.dataclass
class CastEntry:
    id: str
    name: str
    aliases: list[str]
    origin: str  # "cast" or "auto:<episode>"


class Novel:
    def __init__(self, root: Path):
        self.root = root.resolve()
        config_path = self.root / "novel.toml"
        if not config_path.is_file():
            raise KitError(f"novel.toml 이 없습니다: {self.root} — `novel.py init` 으로 만드세요.")
        try:
            user = tomllib.loads(read_text(config_path))
        except tomllib.TOMLDecodeError as exc:
            raise KitError(f"novel.toml 을 읽을 수 없습니다: {exc}") from exc
        self.config = deep_merge(DEFAULTS, user)
        slug = self.config["novel"].get("slug", "")
        if not isinstance(slug, str) or not ID_RE.fullmatch(slug):
            raise KitError(f"novel.toml 의 slug 가 형식에 맞지 않습니다({ID_RE.pattern}): {slug!r}")
        self.slug = slug
        self.title = str(self.config["novel"].get("title") or slug)
        width = self.config["numbering"].get("width", 4)
        if not isinstance(width, int) or not 1 <= width <= 6:
            raise KitError("numbering.width 는 1~6 사이 정수여야 합니다.")
        self.width = width

    # paths -----------------------------------------------------------------
    @property
    def canon_dir(self) -> Path:
        return self.root / "canon"

    @property
    def drafts_dir(self) -> Path:
        return self.root / "drafts"

    @property
    def work_dir(self) -> Path:
        return self.drafts_dir / ".work"

    @property
    def trash_dir(self) -> Path:
        return self.drafts_dir / ".trash"

    @property
    def memory_dir(self) -> Path:
        return self.root / "memory"

    @property
    def records_dir(self) -> Path:
        return self.memory_dir / "records"

    @property
    def failures_dir(self) -> Path:
        return self.memory_dir / ".failures"

    @property
    def episodes_dir(self) -> Path:
        return self.memory_dir / "episodes"

    @property
    def characters_dir(self) -> Path:
        return self.memory_dir / "characters"

    @property
    def threads_file(self) -> Path:
        return self.memory_dir / "threads.md"

    @property
    def generation_file(self) -> Path:
        return self.memory_dir / ".generation"

    @property
    def index_dir(self) -> Path:
        return self.root / ".index"

    @property
    def index_home(self) -> Path:
        return self.index_dir / "home"

    @property
    def index_db(self) -> Path:
        return self.index_dir / "memtomem.db"

    @property
    def index_stamp(self) -> Path:
        return self.index_dir / "indexed.json"

    @property
    def lock_file(self) -> Path:
        return self.root / ".novel.lock"

    def name(self, number: int) -> str:
        return episode_name(number, self.width)

    # human-owned inputs ----------------------------------------------------
    def read_optional(self, name: str) -> str:
        path = self.root / name
        return read_text(path) if path.is_file() else ""

    def cast_bytes(self) -> bytes:
        path = self.root / "cast.toml"
        return path.read_bytes() if path.is_file() else b""

    def human_cast(self) -> dict[str, CastEntry]:
        raw = self.cast_bytes()
        if not raw:
            return {}
        try:
            data = tomllib.loads(raw.decode("utf-8"))
        except (tomllib.TOMLDecodeError, UnicodeDecodeError) as exc:
            raise InvariantError(f"cast.toml 을 읽을 수 없습니다: {exc}") from exc
        entries = data.get("cast", [])
        if not isinstance(entries, list):
            raise InvariantError("cast.toml 의 [[cast]] 는 목록이어야 합니다.")
        cast: dict[str, CastEntry] = {}
        seen_names: dict[str, str] = {}
        for index, entry in enumerate(entries):
            where = f"cast.toml [[cast]] #{index + 1}"
            if not isinstance(entry, dict):
                raise InvariantError(f"{where}: 표(table)여야 합니다.")
            cid = entry.get("id")
            if not isinstance(cid, str) or not ID_RE.fullmatch(cid):
                raise InvariantError(f"{where}: id 형식 오류({ID_RE.pattern}): {cid!r}")
            if cid in cast:
                raise InvariantError(f"{where}: id 중복: {cid}")
            name = entry.get("name")
            if not isinstance(name, str) or not name.strip():
                raise InvariantError(f"{where}: name 이 비어 있습니다.")
            aliases = entry.get("aliases", [])
            if not isinstance(aliases, list) or not all(
                isinstance(a, str) and a.strip() for a in aliases
            ):
                raise InvariantError(
                    f"{where}: aliases 는 비어 있지 않은 문자열 목록이어야 합니다."
                )
            names = [nfc(name.strip())] + [nfc(a.strip()) for a in aliases]
            for label in names:
                if label in seen_names and seen_names[label] != cid:
                    raise InvariantError(
                        f"{where}: 이름/별칭 '{label}' 이 {seen_names[label]} 와 겹칩니다."
                    )
                seen_names[label] = cid
            cast[cid] = CastEntry(cid, names[0], names[1:], "cast")
        return cast

    # numbered files ----------------------------------------------------------
    def numbered(self, directory: Path, pattern: re.Pattern[str]) -> dict[int, Path]:
        found: dict[int, Path] = {}
        if not directory.is_dir():
            return found
        for path in directory.iterdir():
            match = pattern.fullmatch(path.name)
            if not match:
                continue
            if path.is_symlink() or not path.is_file():
                raise InvariantError(f"일반 파일이 아닙니다: {path.relative_to(self.root)}")
            number = int(match.group(1))
            if number < 1:
                raise InvariantError(f"화 번호는 1 이상이어야 합니다: {path.name}")
            if number in found:
                raise InvariantError(
                    f"같은 화 번호의 파일이 둘 있습니다: {found[number].name}, {path.name}"
                )
            found[number] = path
        return found

    def canon(self) -> dict[int, Path]:
        canon = self.numbered(self.canon_dir, EPISODE_RE)
        if canon:
            missing = [n for n in range(1, max(canon) + 1) if n not in canon]
            if missing:
                raise InvariantError(f"확정본 번호가 비어 있습니다: {missing[0]}화")
        return canon

    def drafts(self) -> dict[int, Path]:
        return self.numbered(self.drafts_dir, EPISODE_RE)

    def records(self) -> dict[int, Path]:
        return self.numbered(self.records_dir, RECORD_RE)

    def failures(self, number: int) -> dict[str, Any]:
        path = self.failures_dir / f"{self.name(number)}.json"
        if not path.is_file():
            return {}
        try:
            data = json.loads(read_text(path))
        except json.JSONDecodeError:
            return {"attempts": 0, "last_error": "실패 기록을 읽을 수 없음"}
        return data if isinstance(data, dict) else {}

    def write_failures(self, number: int, data: dict[str, Any]) -> None:
        atomic_write(
            self.failures_dir / f"{self.name(number)}.json",
            json.dumps(data, ensure_ascii=False, indent=2) + "\n",
        )

    def clear_failures(self, number: int) -> None:
        path = self.failures_dir / f"{self.name(number)}.json"
        if path.exists():
            path.unlink()

    def trash(self, label: str) -> Path:
        target = self.trash_dir / f"{stamp()}-{label}-{uuid.uuid4().hex[:4]}"
        target.mkdir(parents=True, exist_ok=False)
        return target


@contextlib.contextmanager
def locked(novel: Novel, timeout: float | None = None) -> Iterator[None]:
    timeout = LOCK_TIMEOUT_S if timeout is None else timeout
    novel.root.mkdir(parents=True, exist_ok=True)
    try:
        fd = os.open(novel.lock_file, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o644)
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            raise KitError(f"심볼릭 링크는 쓰지 않습니다: {novel.lock_file.name}") from exc
        raise
    try:
        deadline = time.monotonic() + timeout
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    raise KitError("다른 novel.py 명령이 이 작품을 쓰는 중입니다(잠금 대기 초과).")
                time.sleep(0.2)
        try:
            check_layout(novel)
            yield
        finally:
            fcntl.flock(fd, fcntl.LOCK_UN)
    finally:
        os.close(fd)


# ---------------------------------------------------------------------------
# Records: validation and the valid prefix
# ---------------------------------------------------------------------------

RECORD_KEYS = {
    "schema",
    "episode",
    "source_sha256",
    "title",
    "logline",
    "summary",
    "story_time",
    "pov",
    "cast",
    "new_cast",
    "facts",
    "character_updates",
    "threads",
    "ending",
}
UPDATE_KEYS = {"status", "location", "condition", "learned"}

RECORD_EXAMPLE = {
    "schema": 1,
    "episode": 0,
    "source_sha256": "",
    "title": "가제 (60자 이하)",
    "logline": "이 화를 한 줄로 (80자 이하)",
    "summary": "이 화의 줄거리 3~6문장 (600자 이하)",
    "story_time": "이야기 속 시점 (예: 초겨울 밤, 선택)",
    "pov": "시점 인물 id 또는 빈 문자열",
    "cast": ["이 화에 나온 인물 id"],
    "new_cast": [{"id": "new-id", "name": "새 인물 이름", "aliases": ["별칭"]}],
    "facts": [
        {
            "text": "새로 드러난 사실 (200자 이하)",
            "knowers": ["아는 인물 id 또는 reader"],
            "mode": "fact",
        }
    ],
    "character_updates": {
        "인물-id": {
            "status": "alive|dead|missing|unknown",
            "location": "현재 위치",
            "condition": "몸·마음 상태",
            "learned": ["이 화에서 새로 알게 된 것"],
        }
    },
    "threads": [
        {
            "id": "t-key",
            "op": "open|advance|resolve",
            "title": "떡밥 제목(열 때)",
            "note": "무엇이 진행됐나",
        }
    ],
    "ending": "마지막 장면의 장소·시각·인물 상태 (300자 이하)",
}


@dataclasses.dataclass
class CharacterState:
    entry: CastEntry
    status: str = "unknown"
    location: str = ""
    condition: str = ""
    last_seen: int = 0
    learned: list[tuple[int, str]] = dataclasses.field(default_factory=list)
    knows: list[tuple[int, str, str]] = dataclasses.field(default_factory=list)
    log: list[tuple[int, str]] = dataclasses.field(default_factory=list)


@dataclasses.dataclass
class ThreadState:
    id: str
    title: str
    opened: int
    status: str = "open"
    events: list[tuple[int, str, str]] = dataclasses.field(default_factory=list)
    closed: int | None = None


@dataclasses.dataclass
class FoldState:
    characters: dict[str, CharacterState]
    threads: dict[str, ThreadState]
    records: dict[int, dict[str, Any]]
    record_sha: dict[int, str]
    reader_facts: list[tuple[int, str, str]]

    def label(self, cid: str) -> str:
        if cid == READER:
            return "독자"
        character = self.characters.get(cid)
        return character.entry.name if character else cid


@dataclasses.dataclass
class Fold:
    canon: dict[int, Path]
    canon_sha: dict[int, str]
    state: FoldState
    prefix_end: int
    target: int | None
    target_reason: str
    target_errors: list[str]
    generation: str

    @property
    def latest(self) -> int:
        return max(self.canon) if self.canon else 0


def _text(rec: dict[str, Any], key: str, limit: int, errors: list[str], required: bool) -> str:
    value = rec.get(key, "")
    if not isinstance(value, str):
        errors.append(f"{key}: 문자열이어야 합니다.")
        return ""
    if required and not value.strip():
        errors.append(f"{key}: 비어 있으면 안 됩니다.")
    if len(value) > limit:
        errors.append(f"{key}: {limit}자 이하여야 합니다(지금 {len(value)}자).")
    return value


def validate_record(
    rec: Any, number: int, canon_sha: str, state: FoldState, human: dict[str, CastEntry]
) -> list[str]:
    """Return every reason *rec* cannot follow the folded *state* as episode *number*."""
    if not isinstance(rec, dict):
        return ["기록은 JSON 객체여야 합니다."]
    errors: list[str] = []
    unknown = sorted(set(rec) - RECORD_KEYS)
    if unknown:
        errors.append(f"알 수 없는 키: {', '.join(unknown)}")
    if rec.get("schema") != RECORD_SCHEMA:
        errors.append(f"schema: {RECORD_SCHEMA} 이어야 합니다.")
    if rec.get("episode") != number:
        errors.append(f"episode: {number} 이어야 합니다.")
    if rec.get("source_sha256") != canon_sha:
        errors.append("source_sha256: 확정 원고의 값과 다릅니다(지시문에 적힌 값을 그대로 쓰세요).")
    _text(rec, "title", 60, errors, required=True)
    _text(rec, "logline", 80, errors, required=True)
    _text(rec, "summary", 600, errors, required=True)
    _text(rec, "story_time", 60, errors, required=False)
    _text(rec, "ending", 300, errors, required=True)

    known = set(state.characters)
    new_ids: list[str] = []
    new_cast = rec.get("new_cast", [])
    if not isinstance(new_cast, list) or len(new_cast) > 5:
        errors.append("new_cast: 5개 이하의 목록이어야 합니다.")
        new_cast = []
    for index, entry in enumerate(new_cast):
        where = f"new_cast[{index}]"
        if not isinstance(entry, dict) or set(entry) - {"id", "name", "aliases"}:
            errors.append(f"{where}: id·name·aliases 만 가진 객체여야 합니다.")
            continue
        cid = entry.get("id")
        if not isinstance(cid, str) or not ID_RE.fullmatch(cid):
            errors.append(f"{where}.id: 형식 오류({ID_RE.pattern}): {cid!r}")
            continue
        if cid in known and cid not in human:
            errors.append(f"{where}.id: 이미 있는 인물 id 입니다: {cid}")
        if cid in new_ids:
            errors.append(f"{where}.id: 같은 기록 안에서 중복: {cid}")
        name = entry.get("name")
        if not isinstance(name, str) or not name.strip() or len(name) > 20:
            errors.append(f"{where}.name: 1~20자 문자열이어야 합니다.")
        aliases = entry.get("aliases", [])
        if (
            not isinstance(aliases, list)
            or len(aliases) > 5
            or not all(isinstance(a, str) and 0 < len(a.strip()) <= 20 for a in aliases)
        ):
            errors.append(f"{where}.aliases: 20자 이하 문자열 5개 이하여야 합니다.")
        new_ids.append(cid)
    ids = known | set(new_ids)

    cast = rec.get("cast", [])
    if not isinstance(cast, list) or not all(isinstance(c, str) for c in cast):
        errors.append("cast: 인물 id 목록이어야 합니다.")
        cast = []
    for cid in cast:
        if cid not in ids:
            errors.append(f"cast: 등록되지 않은 인물 id: {cid}")
    if len(set(cast)) != len(cast):
        errors.append("cast: 중복된 id 가 있습니다.")
    pov = rec.get("pov", "")
    if not isinstance(pov, str) or (pov and pov not in ids):
        errors.append(f"pov: 빈 문자열이거나 등록된 인물 id 여야 합니다: {pov!r}")

    facts = rec.get("facts", [])
    if not isinstance(facts, list) or len(facts) > 20:
        errors.append("facts: 20개 이하의 목록이어야 합니다.")
        facts = []
    for index, fact in enumerate(facts):
        where = f"facts[{index}]"
        if not isinstance(fact, dict) or set(fact) - {"text", "knowers", "mode"}:
            errors.append(f"{where}: text·knowers·mode 만 가진 객체여야 합니다.")
            continue
        text = fact.get("text")
        if not isinstance(text, str) or not text.strip() or len(text) > 200:
            errors.append(f"{where}.text: 1~200자 문자열이어야 합니다.")
        knowers = fact.get("knowers")
        if not isinstance(knowers, list) or not knowers:
            errors.append(f"{where}.knowers: 아는 인물 id(또는 reader) 목록이어야 합니다.")
        else:
            for knower in knowers:
                if not isinstance(knower, str):
                    errors.append(f"{where}.knowers: 인물 id 문자열이어야 합니다: {knower!r}")
                elif knower != READER and knower not in ids:
                    errors.append(f"{where}.knowers: 등록되지 않은 인물 id: {knower}")
        if fact.get("mode") not in FACT_MODES:
            errors.append(f"{where}.mode: {'|'.join(FACT_MODES)} 중 하나여야 합니다.")

    updates = rec.get("character_updates", {})
    if not isinstance(updates, dict):
        errors.append("character_updates: 인물 id 를 키로 하는 객체여야 합니다.")
        updates = {}
    for cid, update in updates.items():
        where = f"character_updates.{cid}"
        if cid not in ids:
            errors.append(f"{where}: 등록되지 않은 인물 id")
            continue
        if not isinstance(update, dict) or not update or set(update) - UPDATE_KEYS:
            errors.append(
                f"{where}: status·location·condition·learned 중 하나 이상을 가진 객체여야 합니다."
            )
            continue
        if "status" in update and update["status"] not in STATUSES:
            errors.append(f"{where}.status: {'|'.join(STATUSES)} 중 하나여야 합니다.")
        for key, limit in (("location", 60), ("condition", 100)):
            if key in update and (not isinstance(update[key], str) or len(update[key]) > limit):
                errors.append(f"{where}.{key}: {limit}자 이하 문자열이어야 합니다.")
        learned = update.get("learned", [])
        if (
            not isinstance(learned, list)
            or len(learned) > 5
            or not all(isinstance(item, str) and 0 < len(item.strip()) <= 150 for item in learned)
        ):
            errors.append(f"{where}.learned: 150자 이하 문자열 5개 이하여야 합니다.")

    threads = rec.get("threads", [])
    if not isinstance(threads, list) or len(threads) > 10:
        errors.append("threads: 10개 이하의 목록이어야 합니다.")
        threads = []
    touched: set[str] = set()
    for index, thread in enumerate(threads):
        where = f"threads[{index}]"
        if not isinstance(thread, dict) or set(thread) - {"id", "op", "title", "note"}:
            errors.append(f"{where}: id·op·title·note 만 가진 객체여야 합니다.")
            continue
        tid = thread.get("id")
        if not isinstance(tid, str) or not ID_RE.fullmatch(tid):
            errors.append(f"{where}.id: 형식 오류({ID_RE.pattern}): {tid!r}")
            continue
        if tid in touched:
            errors.append(f"{where}.id: 한 기록에서 같은 떡밥을 두 번 다룰 수 없습니다: {tid}")
        touched.add(tid)
        op = thread.get("op")
        if op not in THREAD_OPS:
            errors.append(f"{where}.op: {'|'.join(THREAD_OPS)} 중 하나여야 합니다.")
            continue
        existing = state.threads.get(tid)
        if op == "open":
            if existing is not None:
                errors.append(f"{where}: 이미 있는 떡밥 id 입니다: {tid}")
            title = thread.get("title")
            if not isinstance(title, str) or not title.strip() or len(title) > 60:
                errors.append(f"{where}.title: 떡밥을 열 때는 1~60자 제목이 필요합니다.")
        elif existing is None or existing.status != "open":
            errors.append(f"{where}: 열려 있는 떡밥이 아닙니다: {tid}")
        note = thread.get("note", "")
        if not isinstance(note, str) or len(note) > 200:
            errors.append(f"{where}.note: 200자 이하 문자열이어야 합니다.")
    return errors


def apply_record(rec: dict[str, Any], number: int, state: FoldState) -> None:
    for entry in rec.get("new_cast", []):
        cid = entry["id"]
        if cid not in state.characters:
            name = nfc(entry["name"].strip())
            aliases = [nfc(a.strip()) for a in entry.get("aliases", [])]
            state.characters[cid] = CharacterState(CastEntry(cid, name, aliases, f"auto:{number}"))
    for cid in rec.get("cast", []):
        state.characters[cid].last_seen = number
    for cid, update in rec.get("character_updates", {}).items():
        character = state.characters[cid]
        changes = []
        if "status" in update:
            character.status = update["status"]
            changes.append(STATUS_KO[update["status"]])
        if update.get("location"):
            character.location = update["location"]
            changes.append(f"위치 {update['location']}")
        if update.get("condition"):
            character.condition = update["condition"]
            changes.append(update["condition"])
        for item in update.get("learned", []):
            character.learned.append((number, item))
            changes.append(f"앎: {item}")
        if changes:
            character.log.append((number, " / ".join(changes)))
        character.last_seen = max(character.last_seen, number)
    for fact in rec.get("facts", []):
        for knower in fact["knowers"]:
            entry = (number, fact["text"], fact["mode"])
            if knower == READER:
                state.reader_facts.append(entry)
            else:
                state.characters[knower].knows.append(entry)
    for thread in rec.get("threads", []):
        tid, op, note = thread["id"], thread["op"], thread.get("note", "")
        if op == "open":
            state.threads[tid] = ThreadState(tid, thread["title"].strip(), number)
        current = state.threads[tid]
        current.events.append((number, op, note))
        if op == "resolve":
            current.status = "closed"
            current.closed = number
    state.records[number] = rec


def compute_generation(record_sha: dict[int, str], cast_bytes: bytes) -> str:
    digest = hashlib.sha256()
    digest.update(f"render={RENDER_VERSION}\ncast={sha256_bytes(cast_bytes)}\n".encode())
    for number in sorted(record_sha):
        digest.update(f"{number}:{record_sha[number]}\n".encode())
    return digest.hexdigest()[:16]


def fold(novel: Novel) -> Fold:
    """Fold records from episode 1 while each exists, matches canon and validates.

    The prefix that survives is the only memory the kit trusts; the first episode
    after it is the extraction target.
    """
    canon = novel.canon()
    canon_sha = {number: sha256_file(path) for number, path in canon.items()}
    human = novel.human_cast()
    state = FoldState(
        characters={cid: CharacterState(entry) for cid, entry in human.items()},
        threads={},
        records={},
        record_sha={},
        reader_facts=[],
    )
    records = novel.records()
    prefix_end = 0
    target: int | None = None
    reason = ""
    errors: list[str] = []
    for number in sorted(canon):
        path = records.get(number)
        if path is None:
            target, reason = number, "missing"
            break
        raw = path.read_bytes()
        try:
            rec = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            target, reason, errors = number, "invalid", [f"JSON 을 읽을 수 없습니다: {exc}"]
            break
        if isinstance(rec, dict) and rec.get("source_sha256") != canon_sha[number]:
            target, reason = number, "stale"
            break
        try:
            problems = validate_record(rec, number, canon_sha[number], state, human)
        except (TypeError, AttributeError, KeyError, ValueError) as exc:
            problems = [f"기록 구조를 해석할 수 없습니다: {type(exc).__name__}: {exc}"]
        if problems:
            target, reason, errors = number, "invalid", problems
            break
        apply_record(rec, number, state)
        state.record_sha[number] = sha256_bytes(raw)
        prefix_end = number
    generation = compute_generation(state.record_sha, novel.cast_bytes())
    return Fold(canon, canon_sha, state, prefix_end, target, reason, errors, generation)


# ---------------------------------------------------------------------------
# Caches rendered from the prefix
# ---------------------------------------------------------------------------


def flat(text: Any) -> str:
    """One line of text: free text in a record may hold line breaks, which split a rendered item."""
    return " ".join(str(text).split())


def fact_line(fact: dict[str, Any], state: FoldState) -> str:
    who = ", ".join(state.label(k) for k in fact["knowers"])
    return f"[{who}] {flat(fact['text'])} ({MODE_KO[fact['mode']]})"


def update_line(cid: str, update: dict[str, Any], state: FoldState) -> str:
    parts = []
    if "status" in update:
        parts.append(STATUS_KO[update["status"]])
    if update.get("location"):
        parts.append(f"위치 {flat(update['location'])}")
    if update.get("condition"):
        parts.append(flat(update["condition"]))
    parts += [f"앎: {flat(item)}" for item in update.get("learned", [])]
    return f"{state.label(cid)}: {' | '.join(parts)}"


def thread_line(thread: dict[str, Any], state: FoldState) -> str:
    title = flat(state.threads[thread["id"]].title)
    note = f" — {flat(thread['note'])}" if thread.get("note") else ""
    return f"{OP_KO[thread['op']]} `{thread['id']}` {title}{note}"


def render_episode(novel: Novel, number: int, rec: dict[str, Any], state: FoldState) -> str:
    lines = [f"# {number}화 기록 · {flat(rec['title'])}", "", "## 요약", rec["summary"].strip(), ""]
    lines.append(f"한 줄: {flat(rec['logline'])}")
    if rec.get("story_time"):
        lines.append(f"이야기 속 시점: {flat(rec['story_time'])}")
    if rec.get("facts"):
        lines += ["", "## 사실"]
        lines += [f"- {fact_line(fact, state)}" for fact in rec["facts"]]
    updates = rec.get("character_updates", {})
    if updates or rec.get("cast"):
        lines += ["", "## 인물"]
        names = [state.label(c) for c in rec.get("cast", [])]
        if names:
            lines.append(f"- 등장: {', '.join(names)}")
        lines += [f"- {update_line(cid, update, state)}" for cid, update in updates.items()]
    if rec.get("threads"):
        lines += ["", "## 떡밥"]
        lines += [f"- {thread_line(thread, state)}" for thread in rec["threads"]]
    lines += ["", "## 끝", rec["ending"].strip(), ""]
    return "\n".join(lines)


def render_character(character: CharacterState) -> str:
    entry = character.entry
    origin = "사람(cast.toml)" if entry.origin == "cast" else f"자동({entry.origin[5:]}화 기록)"
    lines = [f"# {entry.name} ({entry.id})", ""]
    if entry.aliases:
        lines.append(f"- 별칭: {', '.join(entry.aliases)}")
    lines.append(f"- 등록: {origin}")
    lines += ["", "## 현재 상태"]
    lines.append(f"- 상태: {STATUS_KO[character.status]}")
    if character.location:
        lines.append(f"- 위치: {character.location}")
    if character.condition:
        lines.append(f"- 컨디션: {character.condition}")
    seen = f"{character.last_seen}화" if character.last_seen else "아직 없음"
    lines.append(f"- 마지막 등장: {seen}")
    if character.knows or character.learned:
        lines += ["", "## 알고 있는 것"]
        for number, text, mode in character.knows:
            lines.append(f"- ({number}화, {MODE_KO[mode]}) {text}")
        for number, text in character.learned:
            lines.append(f"- ({number}화) {text}")
    if character.log:
        lines += ["", "## 상태 기록"]
        for number, text in character.log:
            lines.append(f"- {number}화: {text}")
    lines.append("")
    return "\n".join(lines)


def render_threads(state: FoldState) -> str:
    lines = ["# 떡밥 장부", "", "## 열림"]
    opened = [t for t in state.threads.values() if t.status == "open"]
    closed = [t for t in state.threads.values() if t.status == "closed"]
    if not opened:
        lines.append("- 없음")
    for thread in sorted(opened, key=lambda t: t.opened):
        last = thread.events[-1]
        note = f": {last[2]}" if last[2] else ""
        lines.append(
            f"- `{thread.id}` {thread.title} — {thread.opened}화 열림, 마지막 {last[0]}화{note}"
        )
    lines += ["", "## 닫힘"]
    if not closed:
        lines.append("- 없음")
    for thread in sorted(closed, key=lambda t: t.opened):
        lines.append(
            f"- `{thread.id}` {thread.title} — {thread.opened}화 열림 → {thread.closed}화 닫힘"
        )
    if state.reader_facts:
        lines += ["", "## 독자만 아는 것"]
        for number, text, mode in state.reader_facts:
            lines.append(f"- ({number}화, {MODE_KO[mode]}) {text}")
    lines.append("")
    return "\n".join(lines)


def cache_files(novel: Novel, result: Fold) -> dict[Path, str]:
    files: dict[Path, str] = {}
    state = result.state
    for number, rec in state.records.items():
        files[novel.episodes_dir / f"{novel.name(number)}.md"] = render_episode(
            novel, number, rec, state
        )
    characters_root = novel.characters_dir.resolve() if novel.characters_dir.exists() else None
    for cid, character in state.characters.items():
        path = novel.characters_dir / f"{cid}.md"
        if characters_root is not None and path.resolve().parent != characters_root:
            raise InvariantError(f"인물 캐시 경로가 characters 밖을 가리킵니다: {cid}")
        files[path] = render_character(character)
    files[novel.threads_file] = render_threads(state)
    return files


def cache_drift(novel: Novel, result: Fold) -> tuple[dict[Path, str], list[Path], set[Path]]:
    """Rendered cache files, the ones missing or different on disk, and stray ones."""
    files = cache_files(novel, result)
    stale = [
        path
        for path, text in files.items()
        if not path.is_file() or path.read_bytes() != text.encode("utf-8")
    ]
    existing: set[Path] = set()
    for directory in (novel.episodes_dir, novel.characters_dir):
        if directory.is_dir():
            existing |= {p for p in directory.iterdir() if p.suffix == ".md"}
    return files, stale, existing - set(files)


def generation_marker(novel: Novel) -> str:
    if not novel.generation_file.is_file():
        return ""
    return novel.generation_file.read_bytes().decode("utf-8", errors="replace").strip()


def caches_current(novel: Novel, result: Fold) -> bool:
    _, stale, extra = cache_drift(novel, result)
    return not stale and not extra and generation_marker(novel) == result.generation


def write_caches(novel: Novel, result: Fold) -> bool:
    """Make the caches equal the rendering of *result*; True when a cached file had to go.

    Every member is compared, not just ``.generation``, so a deleted or hand-edited cache file
    is restored. ``.generation`` is removed before and written after the change set.
    """
    files, stale, extra = cache_drift(novel, result)
    if not stale and not extra and generation_marker(novel) == result.generation:
        return False
    if novel.generation_file.exists():
        novel.generation_file.unlink()
    for path in stale:
        atomic_write(path, files[path])
    for path in extra:
        path.unlink()
    atomic_write(novel.generation_file, result.generation + "\n")
    return bool(extra)


# ---------------------------------------------------------------------------
# memtomem (a store private to the novel)
# ---------------------------------------------------------------------------


class MM:
    """Runs the memtomem CLI against the novel's own store, never the user's."""

    def __init__(self, novel: Novel):
        self.novel = novel
        override = os.environ.get("NOVEL_MM_COMMAND")
        command: Any = json.loads(override) if override else novel.config["index"]["mm_command"]
        if (
            not isinstance(command, list)
            or not command
            or not all(isinstance(c, str) for c in command)
        ):
            raise KitError("index.mm_command 는 비어 있지 않은 문자열 목록이어야 합니다.")
        self.command = command
        head = command[0]
        if os.sep in head:
            self.available = os.access(head, os.X_OK)
        else:
            self.available = shutil.which(head) is not None
        self.reason = "" if self.available else f"memtomem 명령을 찾을 수 없음: {head}"

    def model_cache(self) -> Path:
        configured = self.novel.config["index"].get("model_cache") or ""
        if configured:
            return Path(configured).expanduser().resolve()
        return Path.home() / ".cache" / "novel-kit" / "fastembed"

    def env(self) -> dict[str, str]:
        keep = {"PATH", "LANG", "LC_ALL", "LC_CTYPE", "TMPDIR", "SYSTEMROOT"}
        env = {key: value for key, value in os.environ.items() if key in keep}
        home = self.novel.index_home
        env.update(
            {
                "HOME": str(home),
                "USERPROFILE": str(home),
                "XDG_CONFIG_HOME": str(home / ".config"),
                "XDG_DATA_HOME": str(home / ".local" / "share"),
                "XDG_CACHE_HOME": str(home / ".cache"),
                "XDG_STATE_HOME": str(home / ".local" / "state"),
                "MEMTOMEM_STORAGE__SQLITE_PATH": str(self.novel.index_db),
                "MEMTOMEM_FASTEMBED_CACHE": str(self.model_cache()),
                "MEMTOMEM_INDEXING__MIN_CHUNK_TOKENS": "0",
                "MEMTOMEM_INDEXING__TARGET_CHUNK_TOKENS": "0",
                "PYTHON_DOTENV_DISABLED": "1",
                "PYTHONDONTWRITEBYTECODE": "1",
                "PYTHONIOENCODING": "utf-8",
                "NO_COLOR": "1",
            }
        )
        return env

    def check_paths(self) -> None:
        """Refuse before memtomem opens anything outside the novel folder."""
        root = self.novel.root
        index = self.novel.index_dir
        for path in (index, self.novel.index_home, self.novel.index_db):
            if path.is_symlink():
                raise KitError(f"심볼릭 링크는 쓰지 않습니다: {path}")
        if index.exists() and not index.resolve().is_relative_to(root):
            raise KitError(f".index 가 작품 폴더 밖을 가리킵니다: {index.resolve()}")
        if self.novel.index_db.parent.resolve() != index.resolve():
            raise KitError("색인 DB 경로가 .index 안이 아닙니다.")
        found = find_symlink(index)
        if found is not None:
            raise KitError(f"색인 폴더 안에 심볼릭 링크가 있습니다: {found}")

    def run(self, args: list[str], timeout: int = MM_TIMEOUT_S) -> subprocess.CompletedProcess[str]:
        self.check_paths()
        self.novel.index_home.mkdir(parents=True, exist_ok=True)
        return subprocess.run(
            [*self.command, *args],
            cwd=self.novel.index_dir,
            env=self.env(),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            check=False,
        )

    def initialized(self) -> bool:
        return (self.novel.index_home / ".memtomem" / "config.json").is_file()


def indexed_files(novel: Novel, result: Fold) -> list[str]:
    files = [f"canon/{path.name}" for path in result.canon.values()]
    files += [f"memory/episodes/{novel.name(n)}.md" for n in result.state.records]
    return sorted(files)


def read_index_stamp(novel: Novel) -> dict[str, Any] | None:
    if not novel.index_stamp.is_file():
        return None
    try:
        data = json.loads(read_text(novel.index_stamp))
    except (json.JSONDecodeError, UnicodeDecodeError):
        return None
    return data if isinstance(data, dict) else None


def index_current(novel: Novel, result: Fold) -> bool:
    data = read_index_stamp(novel)
    return (
        data is not None
        and novel.index_db.is_file()
        and data.get("generation") == result.generation
        and data.get("canon") == {str(n): s for n, s in sorted(result.canon_sha.items())}
        and data.get("files") == indexed_files(novel, result)
    )


def ensure_index(novel: Novel, result: Fold, fresh: bool = False) -> str:
    """Bring the private store up to date. Returns a short status; never raises for mm.

    Isolation is checked before any index file is read or removed. The previous stamp stays
    in place until a run succeeds, so an interrupted rebuild is detected and repeated: a
    missing stamp, a missing database or a stamp naming files that are gone all force a
    rebuild from an empty store (a directory ``mm index`` never hides vanished files).
    """
    mm = MM(novel)
    if not mm.available:
        return f"unavailable: {mm.reason}"
    try:
        mm.check_paths()
    except KitError as exc:
        return f"failed: {exc}"
    if not mm.initialized():
        return "uninitialized: `novel.py setup-index` 가 필요합니다"
    if not fresh and index_current(novel, result):
        return "current"
    stamp_data = read_index_stamp(novel)
    current_files = indexed_files(novel, result)
    previous = stamp_data.get("files", []) if stamp_data else []
    rebuild = (
        fresh
        or stamp_data is None
        or not novel.index_db.is_file()
        or not isinstance(previous, list)
        or bool(set(previous) - set(current_files))
    )
    if rebuild:
        # Mark the rebuild before destroying anything: until both directories are indexed the
        # stamp names no generation (never "current") and keeps every file it ever listed.
        pending = {
            "pending_rebuild": True,
            "files": sorted(
                set(previous if isinstance(previous, list) else []) | set(current_files)
            ),
        }
        atomic_write(novel.index_stamp, json.dumps(pending, ensure_ascii=False, indent=2) + "\n")
        for suffix in ("", "-wal", "-shm"):
            path = Path(str(novel.index_db) + suffix)
            if path.exists():
                path.unlink()
    for directory in (novel.canon_dir, novel.episodes_dir):
        directory.mkdir(parents=True, exist_ok=True)
        try:
            done = mm.run(["index", str(directory)])
        except (OSError, subprocess.TimeoutExpired, KitError) as exc:
            return f"failed: {exc}"
        if done.returncode != 0:
            tail = done.stderr.strip()[-300:]
            return f"failed: mm index {directory.name} rc={done.returncode}: {tail}"
    new_stamp = {
        "generation": result.generation,
        "canon": {str(n): s for n, s in sorted(result.canon_sha.items())},
        "files": current_files,
        "indexed_at": iso(),
    }
    atomic_write(novel.index_stamp, json.dumps(new_stamp, ensure_ascii=False, indent=2) + "\n")
    return "current"


# ---------------------------------------------------------------------------
# Repair preamble shared by every writing command
# ---------------------------------------------------------------------------


# Trees the kit creates, replaces, moves, chmods or deletes files in. Listing every directory the
# kit writes to missed new ones as they were added, so the whole tree is scanned instead.
MANAGED_TREES = ("canon", "drafts", "memory", ".index", ".kit")


def find_symlink(top: Path, skip: Path | None = None) -> Path | None:
    """Return the first symlink at or under *top*, without following any; *skip* is not entered."""
    if top.is_symlink():
        return top
    pending = [top] if top.is_dir() else []
    while pending:
        with os.scandir(pending.pop()) as entries:
            for entry in entries:
                if entry.is_symlink():
                    return Path(entry.path)
                if entry.is_dir(follow_symlinks=False) and Path(entry.path) != skip:
                    pending.append(Path(entry.path))
    return None


def check_layout(novel: Novel) -> None:
    """Refuse to change anything when a symlink sits anywhere the kit writes.

    A symlinked directory sends writes elsewhere (``memory/episodes`` -> ``canon`` turned cache
    maintenance into manuscript loss) and a symlinked manuscript is chmod-ed in place of the real
    file. The kit never writes into an existing trash entry, so those archives are not scanned.
    """
    check_managed_trees(novel.root)


def check_managed_trees(root: Path) -> None:
    """The body of :func:`check_layout`; ``init`` calls it before a novel folder is complete."""
    for rel in MANAGED_TREES:
        found = find_symlink(root / rel, skip=root / "drafts" / ".trash")
        if found is not None:
            raise InvariantError(f"심볼릭 링크는 쓰지 않습니다: {found.relative_to(root)}")
        if (root / rel).exists() and not (root / rel).is_dir():
            raise InvariantError(f"폴더여야 합니다: {rel}")


def repair(novel: Novel, fresh_index: bool = False) -> tuple[Fold, str]:
    check_layout(novel)
    for directory in (novel.canon_dir, novel.drafts_dir, novel.records_dir):
        directory.mkdir(parents=True, exist_ok=True)
    result = fold(novel)
    for path in result.canon.values():
        if path.stat().st_mode & 0o222:
            os.chmod(path, 0o444)
    drafts = novel.drafts()
    for path in list(novel.drafts_dir.iterdir()):
        match = NOTES_RE.fullmatch(path.name)
        if match and int(match.group(1)) not in drafts:
            # Notes without their draft are left by an interrupted approve/discard/publish.
            shutil.move(str(path), novel.trash(f"notes-{match.group(1)}") / path.name)
    if novel.work_dir.is_dir():
        limit = float(novel.config["work"]["stale_hours"]) * 3600
        for run in novel.work_dir.iterdir():
            if run.is_dir() and RUN_ID_RE.fullmatch(run.name):
                if not (run / "run.json").is_file():
                    # Only `next` creates run dirs (with run.json); anything else is a write the
                    # agent made after publishing, which recreated the archived folder.
                    shutil.move(str(run), novel.trash(f"leftover-{run.name}") / run.name)
                elif time.time() - run.stat().st_mtime > limit:
                    shutil.move(str(run), novel.trash(f"stale-{run.name}") / run.name)
    removed = write_caches(novel, result)
    index_status = ensure_index(novel, result, fresh=fresh_index or removed)
    return result, index_status


# ---------------------------------------------------------------------------
# Context pack
# ---------------------------------------------------------------------------


@dataclasses.dataclass
class Section:
    key: str
    title: str
    text: str
    required: bool = False
    note: str = ""


def mentioned_characters(text: str, state: FoldState) -> list[str]:
    body = nfc(text)
    found = []
    for cid, character in state.characters.items():
        labels = [character.entry.name, *character.entry.aliases]
        if any(label and label in body for label in labels):
            found.append(cid)
    return found


def recall_queries(novel: Novel, result: Fold) -> list[str]:
    queries = []
    next_text = novel.read_optional("next.md").strip()
    if next_text:
        queries.append(next_text[:500])
    opened = [t for t in result.state.threads.values() if t.status == "open"]
    opened.sort(key=lambda t: t.events[-1][0])
    queries += [t.title for t in opened[:3]]
    if result.canon:
        tail_chars = int(novel.config["index"]["query_tail_chars"])
        tail = read_text(result.canon[result.latest])[-tail_chars:].strip()
        if tail:
            queries.append(tail)
    return [q for q in queries if q.strip()]


def overlap(text: str, query_grams: list[set[str]]) -> float:
    grams = bigrams(text)
    return sum(len(grams & q) / (len(q) or 1) for q in query_grams)


def recall_from_files(result: Fold, queries: list[str], candidates: list[int]) -> list[int]:
    scores: dict[int, float] = {}
    query_grams = [bigrams(q) for q in queries]
    for number in candidates:
        rec = result.state.records[number]
        blob = " ".join(
            [rec["title"], rec["logline"], rec["summary"], rec["ending"]]
            + [f["text"] for f in rec.get("facts", [])]
        )
        score = overlap(blob, query_grams)
        if score > 0:
            scores[number] = score
    return sorted(scores, key=lambda n: (-scores[n], n))


SENTENCE_TERMINATORS = ".!?…"
# Below this share a recalled episode has room for its heading and little else, so fewer
# episodes are shown instead (the default 1,200-character budget still shows three).
MIN_RECALL_SHARE = 300


def closes(char: str) -> bool:
    """A closing quote or bracket, by Unicode category rather than a hand-kept list."""
    return char in "\"'" or unicodedata.category(char) in ("Pe", "Pf")


def sentences(text: str) -> list[str]:
    """Split prose after a run of . ! ? or …, then any closing quotes or brackets, then a space.

    A decimal point is not followed by a space, and a last sentence without a final period is
    kept; line breaks count as spaces.
    """
    prose = flat(text)
    out: list[str] = []
    start = i = 0
    while i < len(prose):
        if prose[i] not in SENTENCE_TERMINATORS:
            i += 1
            continue
        while i < len(prose) and prose[i] in SENTENCE_TERMINATORS:
            i += 1
        while i < len(prose) and closes(prose[i]):
            i += 1
        if i < len(prose) and prose[i] == " ":
            out.append(prose[start:i])
            start = i + 1
    out.append(prose[start:])
    return [s.strip() for s in out if s.strip()]


def excerpt_candidates(rec: dict[str, Any], state: FoldState) -> list[str]:
    """Quotable items of a record, in the order ``render_episode`` shows them.

    Built from the record with the renderer's own item formatters, not by re-reading rendered
    text: re-split into physical lines, a fact holding a line break lost its knowers and mode.
    The title is left to the recall heading; the summary and the ending are split into sentences
    labelled with their section.
    """
    lines = [f"요약: {s}" for s in sentences(rec["summary"])]
    lines.append(f"한 줄: {flat(rec['logline'])}")
    if rec.get("story_time"):
        lines.append(f"이야기 속 시점: {flat(rec['story_time'])}")
    lines += [fact_line(fact, state) for fact in rec.get("facts", [])]
    names = [state.label(c) for c in rec.get("cast", [])]
    if names:
        lines.append(f"등장: {', '.join(names)}")
    updates = rec.get("character_updates", {})
    lines += [update_line(cid, update, state) for cid, update in updates.items()]
    lines += [thread_line(thread, state) for thread in rec.get("threads", [])]
    lines += [f"끝: {s}" for s in sentences(rec["ending"])]
    return lines


def recall_excerpt(
    state: FoldState,
    number: int,
    queries: list[str],
    limit: int = 4,
    room: int | None = None,
) -> list[str]:
    """Up to *limit* items of an episode's record that match the queries, in document order.

    Quoting record items keeps what the record says about a fact (who knows it, and whether it
    is a fact, a belief or a claim) and reaches a match in the summary or the ending. Priority:
    each query's best item, in query order (``next.md``, open threads, the latest tail) — ranked
    on the summed score alone, a short query such as a thread title filled every slot — then the
    rest by summed score, ties in document order. *room* (characters, rendered as ``- item``
    lines) is spent in that priority before document order is restored. Items are never cut: a
    cut dropped the knowers or the mode, or kept a prefix that missed the match, so an item that
    does not fit is skipped.
    """
    candidates = excerpt_candidates(state.records[number], state)
    grams = [bigrams(line) for line in candidates]
    query_grams = [bigrams(q) for q in queries]
    order: list[int] = []
    for query in query_grams:
        shared = [len(g & query) for g in grams]
        if shared and max(shared) > 0 and shared.index(max(shared)) not in order:
            order.append(shared.index(max(shared)))
    order += sorted(
        (i for i in range(len(candidates)) if i not in order),
        key=lambda i: (-overlap(candidates[i], query_grams), i),
    )
    kept: list[int] = []
    for i in order:
        if len(kept) == limit:
            break
        if room is not None:
            cost = len(candidates[i]) + 3  # "- " and the line break
            if cost > room:
                continue
            room -= cost
        kept.append(i)
    return [candidates[i] for i in sorted(kept)]


def recall(novel: Novel, result: Fold, index_status: str) -> tuple[list[int], str]:
    recent = int(novel.config["pack"]["recent"])
    cutoff = result.latest - recent
    candidates = [n for n in result.state.records if n <= cutoff]
    if not candidates:
        return [], "없음(최근 화 밖의 기록이 아직 없음)"
    queries = recall_queries(novel, result)
    if not queries:
        return [], "없음(질의 없음)"
    want = int(novel.config["index"]["recall_episodes"])
    if index_status == "current":
        mm = MM(novel)
        scores: dict[int, float] = {}
        try:
            for query in queries:
                done = mm.run(
                    [
                        "search",
                        query,
                        "--format",
                        "json",
                        "--top-k",
                        str(int(novel.config["index"]["recall_top_k"])),
                        "--source-filter",
                        str(novel.episodes_dir) + os.sep,
                        "--no-rerank",
                    ]
                )
                if done.returncode != 0:
                    raise KitError(f"mm search rc={done.returncode}")
                hits = json.loads(done.stdout or "[]")
                best: dict[int, int] = {}
                for hit in hits:
                    match = EPISODE_RE.fullmatch(Path(str(hit.get("source", ""))).name)
                    if not match:
                        continue
                    number = int(match.group(1))
                    if number in candidates and number not in best:
                        best[number] = int(hit.get("rank", len(best) + 1))
                for number, rank in best.items():
                    scores[number] = scores.get(number, 0.0) + 1.0 / (60 + rank)
        except (
            KitError,
            OSError,
            subprocess.TimeoutExpired,
            json.JSONDecodeError,
            ValueError,
        ) as exc:
            ranked = recall_from_files(result, queries, candidates)[:want]
            return ranked, f"파일 순위(memtomem 검색 실패: {exc})"
        ranked = sorted(scores, key=lambda n: (-scores[n], n))[:want]
        note = "memtomem" if len(ranked) >= want else f"memtomem({len(ranked)}화만 찾음)"
        return ranked, note
    ranked = recall_from_files(result, queries, candidates)[:want]
    return ranked, f"파일 순위(색인 {index_status})"


def run_command(novel: Novel, *args: str) -> str:
    parts = [sys.executable, str(Path(__file__).resolve()), "--novel", str(novel.root), *args]
    return " ".join(shlex.quote(part) for part in parts)


def character_card(character: CharacterState) -> list[str]:
    entry = character.entry
    alias = f" / {', '.join(entry.aliases)}" if entry.aliases else ""
    lines = [f"### {entry.name} ({entry.id}{alias})"]
    state = [STATUS_KO[character.status]]
    if character.location:
        state.append(f"위치 {character.location}")
    if character.condition:
        state.append(character.condition)
    if character.last_seen:
        state.append(f"마지막 등장 {character.last_seen}화")
    lines.append("- " + " | ".join(state))
    for number, text, mode in character.knows[-3:]:
        lines.append(f"- 앎({number}화, {MODE_KO[mode]}): {text}")
    for number, text in character.learned[-2:]:
        lines.append(f"- 앎({number}화): {text}")
    return lines


def build_draft_sections(
    novel: Novel, result: Fold, number: int, run_dir: Path, index_status: str
) -> list[Section]:
    cfg_draft = novel.config["draft"]
    budget = novel.config["pack"]["budget"]
    state = result.state
    sections: list[Section] = []
    publish = run_command(novel, "publish", "--run", run_dir.name)
    search = run_command(novel, "search", "<질의>")
    task = "\n".join(
        [
            f"작품: [{novel.title}] ({novel.slug})",
            f"다음 화: {number}화",
            f"작업 폴더: {run_dir}",
            "",
            "할 일:",
            f"1. 아래 팩을 읽고 {number}화 초안을 한국어로 쓴다. 분량 {cfg_draft['length_hint']}, "
            f"장면 전환 {cfg_draft['scene_changes']}회 이내. 설정집의 문체와 금지 사항을 지킨다.",
            "2. 장면마다 작업 폴더에 scene-1.md, scene-2.md … 로 따로 저장한다. 각 파일은 "
            "`## 장면 N · 장소/시점` 한 줄로 시작하고, 한 줄에 한 문단, 문단 사이 빈 줄, `***` 금지.",
            "3. 가제 한 줄을 작업 폴더의 title.txt 에, 3줄 줄거리와 자체 점검(설정·말투·떡밥과 어긋날 수 "
            "있는 곳)을 notes.md 에 쓴다. 마지막 장면은 다음 화가 궁금해지게 끝낸다.",
            f"4. 게시: {publish} — 게시하면 작업 폴더가 정리되므로 그 뒤에는 아무 파일도 쓰지 않는다.",
            "5. 최종 응답: 첫 줄은 ["
            + novel.title
            + "], 이어서 화 번호·가제·3줄 줄거리·점검 메모 요약. "
            "게시가 실패하면 오류 메시지를 그대로 보고한다.",
            "",
            "규칙: 본문에는 'N화' 같은 회차 번호나 팩·기록 같은 작업 용어를 쓰지 않는다(지난 일은 "
            "이야기 속 시점으로 말한다). 한국어로만 쓰고 한자·중국어·영어 문장을 섞지 않는다. "
            "작업 폴더 밖의 파일을 만들거나 고치지 않는다. 과거 내용이 궁금하면 "
            f"`{search}` 로 찾아본다.",
        ]
    )
    sections.append(Section("task", "작업 지시", task, required=True))
    bible = novel.read_optional("bible.md").strip() or "(설정집 없음)"
    sections.append(Section("bible", "설정집", bible, required=True))
    next_text = (
        novel.read_optional("next.md").strip() or "(지정 없음 — 앞 흐름을 자연스럽게 잇는다)"
    )
    sections.append(Section("next", "다음 화 방향", next_text, required=True))

    records = state.records
    order = sorted(records)
    recent_n = int(novel.config["pack"]["recent"])
    recent = order[-recent_n:]
    older = [n for n in order if n not in recent]
    logline_rows = [f"- {n}화 · {records[n]['title']} — {records[n]['logline']}" for n in older]
    kept, dropped = keep_last_lines(logline_rows, budget["loglines"])
    note = f"{dropped}개 탈락(오래된 화) — 아크 요약 필요" if dropped else ""
    sections.append(
        Section("loglines", "지난 줄거리(한 줄씩)", "\n".join(kept) or "(없음)", note=note)
    )

    recent_rows: list[str] = []
    for n in recent:
        recent_rows += [f"### {n}화 · {records[n]['title']}", records[n]["summary"].strip()]
    if recent:
        latest_rec = records[recent[-1]]
        recent_rows.append(f"### {recent[-1]}화가 끝난 상태")
        for cid, update in latest_rec.get("character_updates", {}).items():
            bits = [STATUS_KO[update["status"]]] if "status" in update else []
            bits += [update[k] for k in ("location", "condition") if update.get(k)]
            recent_rows.append(f"- {state.label(cid)}: {' | '.join(bits) or '변화 기록 없음'}")
        recent_rows.append(latest_rec["ending"].strip())
    kept, dropped = keep_last_lines(recent_rows, budget["recent"])
    sections.append(
        Section(
            "recent",
            "최근 화 요약",
            "\n".join(kept) or "(없음)",
            note=f"{dropped}줄 탈락" if dropped else "",
        )
    )

    if result.canon:
        tail = tail_paragraphs(read_text(result.canon[result.latest]), budget["tail"])
        sections.append(
            Section("tail", f"직전 화({result.latest}화) 마지막 부분", tail, required=True)
        )

    opened = sorted(
        (t for t in state.threads.values() if t.status == "open"), key=lambda t: t.opened
    )
    thread_rows = []
    for thread in opened:
        last = thread.events[-1]
        note = f": {last[2]}" if last[2] else ""
        thread_rows.append(
            f"- `{thread.id}` {thread.title} ({thread.opened}화 열림, 마지막 {last[0]}화{note})"
        )
    kept, dropped = clip_lines(thread_rows, budget["threads"])
    sections.append(
        Section(
            "threads",
            "열린 떡밥",
            "\n".join(kept) or "(없음)",
            note=f"{dropped}개 탈락" if dropped else "",
        )
    )

    wanted = mentioned_characters(novel.read_optional("next.md"), state)
    if records:
        wanted += [c for c in records[order[-1]].get("cast", []) if c not in wanted]
    card_rows: list[str] = []
    for cid in wanted[:5]:
        card_rows += character_card(state.characters[cid])
    kept, dropped = clip_lines(card_rows, budget["cast"])
    sections.append(
        Section(
            "cast",
            "이번 화 인물",
            "\n".join(kept) or "(없음)",
            note=f"{dropped}줄 탈락" if dropped else "",
        )
    )

    ranked, path_note = recall(novel, result, index_status)
    queries = recall_queries(novel, result)
    # An equal share for each shown episode, spent in query priority: clipping the joined rows
    # from the top let one episode's long items push out the first query's match and every
    # episode after it. A small budget shows fewer episodes rather than headings alone.
    recall_budget = int(budget["recall"])
    shown = ranked[: max(1, recall_budget // MIN_RECALL_SHARE)]
    share = recall_budget // max(len(shown), 1)
    recall_rows: list[str] = []
    for n in shown:
        heading = f"### {n}화 · {flat(records[n]['title'])}"
        recall_rows.append(heading)
        excerpt = recall_excerpt(state, n, queries, room=share - len(heading) - 1)
        recall_rows += [f"- {line}" for line in excerpt]
    kept, dropped = clip_lines(recall_rows, recall_budget)
    note = f"회수: {path_note}"
    if len(shown) < len(ranked):
        note += f", 예산 때문에 화 {len(ranked) - len(shown)}개 생략"
    if dropped:
        note += f", {dropped}줄 탈락"
    sections.append(Section("recall", "관련 과거 기록", "\n".join(kept) or "(없음)", note=note))
    return sections


def assemble(mode: str, header: list[str], sections: list[Section], max_chars: int) -> str:
    """Join the sections; the reported total is the length of the returned text."""
    body = []
    sizes = []
    notes = []
    for section in sections:
        text = fence_safe(section.text)
        body.append(f"=== {section.title} ===\n{text}")
        sizes.append(f"{section.key} {len(text)}")
        if section.note:
            notes.append(f"{section.key}: {section.note}")

    def render(total: int) -> str:
        info = [
            "=== 팩 정보 ===",
            f"- 섹션 글자 수: {', '.join(sizes)}",
            f"- 합계: {total}자 / 상한 {max_chars}자",
            *[f"- {n}" for n in notes],
        ]
        return "\n\n".join([f"MODE: {mode}", *header, *body, "\n".join(info)]) + "\n"

    text = render(0)
    for _ in range(3):
        text = render(len(text))
        if f"- 합계: {len(text)}자 /" in text:
            break
    return text


# ---------------------------------------------------------------------------
# Commands
# ---------------------------------------------------------------------------


def task_error(message: str) -> str:
    return "\n".join(
        [
            "MODE: ERROR",
            "아무 파일도 만들거나 고치지 말고, 아래 오류를 그대로 보고하라.",
            "",
            fence_safe(message),
            "",
        ]
    )


def held(novel: Novel, number: int) -> bool:
    attempts = int(novel.failures(number).get("attempts", 0))
    return attempts >= int(novel.config["extract"]["max_attempts"])


SKELETON_KEYS = (
    "schema",
    "episode",
    "source_sha256",
    "title",
    "logline",
    "summary",
    "story_time",
    "pov",
    "cast",
    "new_cast",
    "facts",
    "character_updates",
    "threads",
    "ending",
)
SKELETON_EMPTY: dict[str, Any] = {
    "title": "",
    "logline": "",
    "summary": "",
    "story_time": "",
    "pov": "",
    "cast": [],
    "new_cast": [],
    "facts": [],
    "character_updates": {},
    "threads": [],
    "ending": "",
}


def record_skeleton(number: int, sha: str) -> dict[str, Any]:
    """Every record key in order, identity fields filled and every other value empty.

    The agent edits values in this file instead of composing JSON from scratch, which keeps a
    weaker model from inventing keys (observed with a local 27B model). A previous record is
    shown only as a reference: copying its values here would let an untouched skeleton commit
    facts read from a manuscript that has since changed.
    """
    skeleton: dict[str, Any] = {"schema": RECORD_SCHEMA, "episode": number, "source_sha256": sha}
    for key in SKELETON_KEYS[3:]:
        skeleton[key] = copy.deepcopy(SKELETON_EMPTY[key])
    return skeleton


def extract_task(novel: Novel, result: Fold) -> str:
    number = result.target
    assert number is not None
    attempts = int(novel.failures(number).get("attempts", 0)) + 1
    incoming = novel.work_dir / "extract" / f"{novel.name(number)}.json"
    incoming.parent.mkdir(parents=True, exist_ok=True)
    skeleton = record_skeleton(number, result.canon_sha[number])
    atomic_write(incoming, json.dumps(skeleton, ensure_ascii=False, indent=2) + "\n")
    state = result.state
    cast_rows = []
    for cid, character in state.characters.items():
        alias = f" / {', '.join(character.entry.aliases)}" if character.entry.aliases else ""
        cast_rows.append(f"- {cid}: {character.entry.name}{alias} ({STATUS_KO[character.status]})")
    thread_rows = [
        f"- `{t.id}` {t.title} ({t.opened}화 열림)"
        for t in state.threads.values()
        if t.status == "open"
    ]
    canon_text = read_text(result.canon[number])
    record_cmd = run_command(
        novel, "record", str(number), str(incoming), "--expect", result.generation
    )
    again = run_command(novel, "next", "--task", "extract")
    reason = {
        "missing": "아직 기록이 없음",
        "stale": "확정 원고가 기록 이후 바뀜",
        "invalid": "기존 기록이 현재 상태와 맞지 않음",
    }[result.target_reason]
    lines = [
        "MODE: EXTRACT",
        f"작품: [{novel.title}] ({novel.slug})",
        f"대상: {number}화 ({reason}, 시도 {attempts}/{novel.config['extract']['max_attempts']})",
        f"source_sha256: {result.canon_sha[number]}",
        "",
        "=== 작업 지시 ===",
        f"1. 아래 확정 원고를 읽고 {incoming} 파일의 값을 채운다. 이 파일에는 필요한 키가 이미 모두 "
        "들어 있다 — 키를 바꾸거나 더하거나 지우지 말고, schema·episode·source_sha256 은 그대로 둔 채 "
        "빈 값만 채운다. 값의 모양은 아래 예시를 따른다.",
        "   원고에 없는 사실을 만들지 않는다. 등장인물은 등록된 id 를 쓰고, 처음 나온 인물은 new_cast 로 "
        "새 id 를 붙인다. 떡밥 id 는 열 때 정하고 이후 같은 id 를 쓴다.",
        f"2. 실행: {record_cmd}",
        "3. 오류가 나면 메시지에 따라 고쳐 같은 명령을 최대 2번 더 실행한다. 그래도 실패하면 오류를 그대로 "
        "보고하고 멈춘다.",
        f"4. 성공하면 {again} 를 실행하고, 출력이 MODE: EXTRACT 이면 그 지시를 이어서 따른다. 아니면 멈춘다.",
        f"5. 최종 응답: 첫 줄은 [{novel.title}], 이어서 기록한 화 번호와 logline 을 한 줄씩.",
        "규칙: canon/, bible.md, cast.toml, next.md, memory/ 는 수정하지 않는다.",
        "",
        "=== 값 예시 ===",
        json.dumps(
            {**RECORD_EXAMPLE, "episode": number, "source_sha256": result.canon_sha[number]},
            ensure_ascii=False,
            indent=2,
        ),
        "",
        "=== 등록된 인물 (id: 이름 / 별칭) ===",
        "\n".join(cast_rows) or "(없음)",
        "",
        "=== 열린 떡밥 ===",
        "\n".join(thread_rows) or "(없음)",
    ]
    existing = novel.records().get(number)
    if existing is not None:
        try:
            reference = read_text(existing).strip()
        except UnicodeDecodeError as exc:
            reference = f"(UTF-8 로 읽을 수 없어 생략: {exc})"
        lines += [
            "",
            "=== 이 화의 기존 기록 (id 를 유지하는 데 참고, 원고와 다르면 원고를 따른다) ===",
            reference,
        ]
    if result.target_errors:
        lines += ["", "=== 기존 기록의 문제 ===", *[f"- {e}" for e in result.target_errors]]
    lines += ["", f"=== 확정 원고 {number}화 ===", canon_text.strip(), ""]
    text = fence_safe("\n".join(lines))
    # The attempt is counted only once the task exists: a crash while building it is not a try.
    novel.write_failures(
        number,
        {**novel.failures(number), "episode": number, "attempts": attempts, "last_started": iso()},
    )
    return text


def draft_task(novel: Novel, result: Fold, index_status: str) -> str:
    number = result.latest + 1
    run_id = f"{stamp()}-{uuid.uuid4().hex[:6]}"
    run_dir = novel.work_dir / run_id
    sections = build_draft_sections(novel, result, number, run_dir, index_status)
    max_chars = int(novel.config["pack"]["max_chars"])
    required = sum(len(s.text) for s in sections if s.required)
    if required > max_chars:
        raise KitError(
            f"필수 입력(작업 지시·설정집·다음 화 방향·직전 화 꼬리)이 {required}자로 팩 상한 "
            f"{max_chars}자를 넘습니다. bible.md 를 줄이거나 pack.max_chars 를 늘리세요."
        )
    optional = ["recall", "cast", "threads", "loglines", "recent"]
    output = assemble("DRAFT", [], sections, max_chars)
    while len(output) > max_chars and optional:
        key = optional.pop(0)
        for section in sections:
            if section.key == key:
                section.note = (section.note + ", " if section.note else "") + "팩 상한으로 생략"
                section.text = "(생략)"
        output = assemble("DRAFT", [], sections, max_chars)
    if len(output) > max_chars:
        raise KitError(
            f"선택 섹션을 모두 빼도 팩이 {len(output)}자로 상한 {max_chars}자를 넘습니다. "
            "bible.md 를 줄이거나 pack.max_chars 를 늘리세요."
        )
    run_dir.mkdir(parents=True, exist_ok=False)
    run = {
        "episode": number,
        "generation": result.generation,
        "canon_max": result.latest,
        "created": iso(),
        "kit": KIT_VERSION,
    }
    atomic_write(run_dir / "run.json", json.dumps(run, ensure_ascii=False, indent=2) + "\n")
    return output


def cmd_next(novel: Novel, task: str | None) -> tuple[str, str]:
    """Return (stdout, stderr). Exactly one task, an ERROR, or the no-op wake gate."""
    with locked(novel):
        result, index_status = repair(novel)
        if result.target is not None:
            if held(novel, result.target):
                info = novel.failures(result.target)
                return (
                    GATE_LINE + "\n",
                    f"[{novel.title}] {result.target}화 기록이 {info.get('attempts')}회 실패해 보류 중 — "
                    f"사람 확인 필요: {info.get('last_error', '')}\n",
                )
            if task in (None, "extract"):
                return extract_task(novel, result), ""
            return GATE_LINE + "\n", f"[{novel.title}] {result.target}화 기록이 먼저 필요합니다.\n"
        if task == "extract":
            return GATE_LINE + "\n", f"[{novel.title}] 기록할 화가 없습니다.\n"
        pending = novel.drafts()
        if pending:
            first = min(pending)
            return GATE_LINE + "\n", f"[{novel.title}] {first}화 초안이 검토를 기다리는 중입니다.\n"
        return draft_task(novel, result, index_status), ""


def assemble_draft(run_dir: Path, number: int) -> str:
    draft = run_dir / "draft.md"
    if draft.is_file():
        return read_text(draft).strip() + "\n"
    scenes = {}
    for path in run_dir.iterdir():
        match = SCENE_RE.fullmatch(path.name)
        if match:
            scenes[int(match.group(1))] = read_text(path).strip()
    if not scenes:
        raise KitError("작업 폴더에 scene-1.md … 또는 draft.md 가 없습니다.")
    title_path = run_dir / "title.txt"
    title = read_text(title_path).strip().splitlines()[0].strip() if title_path.is_file() else ""
    if not title:
        raise KitError("가제가 없습니다: 작업 폴더의 title.txt 에 한 줄로 쓰세요.")
    parts = [f"# {number}화 · {title}"] + [scenes[n] for n in sorted(scenes)]
    return "\n\n".join(parts) + "\n"


def check_draft(novel: Novel, text: str, number: int) -> list[str]:
    errors = []
    lines = text.splitlines()
    headings = [line for line in lines if line.startswith("# ")]
    if len(headings) != 1 or not re.match(rf"# {number}화(\s|$|·)", headings[0]):
        errors.append(f"제목 줄은 `# {number}화 · 가제` 하나여야 합니다.")
    if not any(line.startswith("## 장면") for line in lines):
        errors.append("`## 장면 N · 장소/시점` 장면 제목이 하나 이상 필요합니다.")
    if any(re.fullmatch(r"\s*(\*\*\*|---)\s*", line) for line in lines):
        errors.append("`***`/`---` 구분선은 쓰지 않습니다(장면은 `## 장면` 으로 나눕니다).")
    body = "\n".join(line for line in lines if not line.startswith("#"))
    size = len(body.strip())
    low, high = int(novel.config["draft"]["min_chars"]), int(novel.config["draft"]["max_chars"])
    if not low <= size <= high:
        errors.append(f"본문 분량이 {size}자입니다({low}~{high}자 범위 밖).")
    return errors


def finish_publish(novel: Novel, run_dir: Path, number: int) -> None:
    """Attach the run's notes and archive the run; safe to repeat after an interruption."""
    notes = run_dir / "notes.md"
    dest = novel.drafts_dir / f"{novel.name(number)}.notes.md"
    if notes.is_file():
        text = read_text(notes)
        if dest.exists() and read_text(dest) != text:
            shutil.move(str(dest), novel.trash(f"notes-replaced-{number}") / dest.name)
        atomic_write(dest, text)
    shutil.move(str(run_dir), novel.trash(f"published-{number}") / run_dir.name)


def cmd_publish(novel: Novel, run_id: str) -> str:
    if not RUN_ID_RE.fullmatch(run_id):
        raise KitError(f"작업 id 형식이 아닙니다: {run_id!r}")
    with locked(novel):
        run_dir = novel.work_dir / run_id
        run_file = run_dir / "run.json"
        if not run_file.is_file():
            raise KitError(f"작업 폴더가 없거나 이미 처리됐습니다: {run_dir}")
        run = json.loads(read_text(run_file))
        number = int(run["episode"])
        text = assemble_draft(run_dir, number)
        drafts = novel.drafts()
        published = drafts.get(number)
        if published is not None and read_text(published) == text:
            # This run's draft is already out (an earlier publish stopped after the move).
            finish_publish(novel, run_dir, number)
            return (
                f"[{novel.title}] {number}화 초안은 이미 게시돼 있습니다 — 남은 정리를 마쳤습니다: "
                f"drafts/{published.name}"
            )
        canon = novel.canon()
        latest = max(canon) if canon else 0
        if number != latest + 1:
            raise KitError(f"{number}화는 다음 화가 아닙니다(확정본 최신 {latest}화).")
        if drafts:
            raise KitError(f"이미 검토 대기 중인 초안이 있습니다: {min(drafts)}화")
        result = fold(novel)
        if result.generation != run["generation"] or result.target is not None:
            raise KitError(
                "초안을 쓰는 동안 확정본이나 기록이 바뀌었습니다. 작업 폴더는 그대로 둡니다."
            )
        problems = check_draft(novel, text, number)
        if problems:
            raise KitError("초안 형식 문제:\n" + "\n".join(f"- {p}" for p in problems))
        target = novel.drafts_dir / f"{novel.name(number)}.md"
        atomic_write(target, text)
        finish_publish(novel, run_dir, number)
    return f"[{novel.title}] {number}화 초안을 게시했습니다: drafts/{target.name} ({len(text)}자)"


def cmd_approve(novel: Novel, number: int) -> str:
    with locked(novel):
        canon = novel.canon()
        drafts = novel.drafts()
        existing = canon.get(number)
        draft = drafts.get(number)
        if existing is not None and draft is None:
            repair(novel)
            return f"[{novel.title}] {number}화는 이미 확정됐습니다: canon/{existing.name}"
        if existing is not None and draft is not None:
            raise KitError(
                f"{number}화 확정본과 초안이 둘 다 있습니다. 아무것도 옮기지 않았습니다 — 직접 확인하세요."
            )
        if draft is None:
            raise KitError(
                f"{number}화 초안이 없습니다(drafts/ 에 게시된 초안만 확정할 수 있습니다)."
            )
        latest = max(canon) if canon else 0
        if number != latest + 1:
            raise KitError(f"{number}화는 다음 화가 아닙니다(확정본 최신 {latest}화).")
        target = novel.canon_dir / f"{novel.name(number)}.md"
        if target.exists():
            raise KitError(f"이미 있습니다: canon/{target.name}")
        os.chmod(draft, 0o444)
        os.rename(draft, target)
        notes = novel.drafts_dir / f"{draft.stem}.notes.md"
        if notes.is_file():
            shutil.move(str(notes), novel.trash(f"approved-{number}") / notes.name)
        repair(novel)
    return (
        f"[{novel.title}] {number}화를 확정했습니다: canon/{target.name}. "
        "다음 실행(또는 '기록 지금')에서 이 화의 기록을 만듭니다."
    )


def cmd_discard(novel: Novel, number: int) -> str:
    with locked(novel):
        draft = novel.drafts().get(number)
        if draft is None:
            raise KitError(f"{number}화 초안이 없습니다.")
        bin_dir = novel.trash(f"discarded-{number}")
        notes = novel.drafts_dir / f"{draft.stem}.notes.md"
        shutil.move(str(draft), bin_dir / draft.name)
        if notes.is_file():
            shutil.move(str(notes), bin_dir / notes.name)
    return f"[{novel.title}] {number}화 초안을 폐기했습니다(휴지통: {bin_dir.relative_to(novel.root)})."


def cmd_record(novel: Novel, number: int, source: Path, expect: str) -> str:
    with locked(novel):
        result = fold(novel)
        try:
            candidate = json.loads(read_text(source))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
            message = f"기록 파일을 읽을 수 없습니다: {exc}"
            if result.target == number:
                novel.write_failures(number, {**novel.failures(number), "last_error": message})
            raise KitError(message) from exc
        existing = novel.records().get(number)
        if number <= result.prefix_end and existing is not None:
            # A resubmission of the record already in the trusted prefix is a no-op; anything
            # else for a settled episode is refused (neither counts as an attempt).
            if json.loads(read_text(existing)) == candidate:
                repair(novel)
                return f"[{novel.title}] {number}화에는 이미 같은 기록이 있습니다(변경 없음)."
            raise KitError(
                f"{number}화에는 이미 유효한 기록이 있습니다. 지금 기록할 화가 아닙니다."
            )
        if result.target != number:
            if result.target is None:
                raise KitError("기록이 필요한 화가 없습니다.")
            raise KitError(f"지금 기록할 화는 {result.target}화입니다.")
        if expect != result.generation:
            raise KitError("기록 기준이 바뀌었습니다. `next --task extract` 로 새 지시를 받으세요.")
        # fold() stopped at the target, so its state is exactly the prefix this record follows.
        try:
            problems = validate_record(
                candidate, number, result.canon_sha[number], result.state, novel.human_cast()
            )
        except (TypeError, AttributeError, KeyError, ValueError) as exc:
            problems = [f"기록 구조를 해석할 수 없습니다: {type(exc).__name__}: {exc}"]
        if problems:
            message = "\n".join(f"- {p}" for p in problems)
            novel.write_failures(number, {**novel.failures(number), "last_error": message[:1000]})
            raise KitError("기록 검증 실패:\n" + message)
        # Replace an existing record in place (it may use a legacy width) rather than add a twin.
        target = existing or novel.records_dir / f"{novel.name(number)}.json"
        atomic_write(target, json.dumps(candidate, ensure_ascii=False, indent=2) + "\n")
        novel.clear_failures(number)
        if source.resolve().is_relative_to(novel.work_dir.resolve()):
            source.unlink()
        after, index_status = repair(novel)
    follow = (
        f"다음 기록 대상: {after.target}화"
        if after.target is not None
        else "모든 확정본의 기록이 최신입니다"
    )
    return (
        f"[{novel.title}] {number}화 기록 저장: {candidate['logline']}\n"
        f"{follow} (유효 구간 1~{after.prefix_end}화, 색인 {index_status})"
    )


def status_report(novel: Novel) -> dict[str, Any]:
    result = fold(novel)
    drafts = novel.drafts()
    attention: list[str] = []
    info: list[str] = []
    for number in sorted(drafts):
        attention.append(f"{number}화 초안 검토 대기: drafts/{drafts[number].name}")
    if result.target is not None:
        failures = novel.failures(result.target)
        attempts = int(failures.get("attempts", 0))
        if held(novel, result.target):
            attention.append(
                f"{result.target}화 기록 보류(시도 {attempts}회) — 사람 확인 필요: "
                f"{failures.get('last_error', '')}".strip()
            )
        elif attempts:
            attention.append(
                f"{result.target}화 기록 재시도 중({attempts}/{novel.config['extract']['max_attempts']}): "
                f"{failures.get('last_error', '')}".strip()
            )
        elif result.target_reason == "stale":
            attention.append(f"{result.target}화 확정본이 기록 이후 바뀜 → 다음 실행에서 다시 기록")
        else:
            info.append(f"{result.target}화 기록 대기(다음 실행에서 처리)")
    runs = []
    if novel.work_dir.is_dir():
        runs = [
            p.name for p in novel.work_dir.iterdir() if p.is_dir() and RUN_ID_RE.fullmatch(p.name)
        ]
    if runs:
        attention.append(f"게시되지 않은 초안 작업 폴더 {len(runs)}개: {', '.join(sorted(runs))}")
    writable = sorted(p.name for p in result.canon.values() if p.stat().st_mode & 0o222)
    if writable:
        attention.append(f"확정본 쓰기 권한이 열려 있음: {', '.join(writable)}")
    bible_len = len(novel.read_optional("bible.md"))
    if bible_len > int(novel.config["pack"]["budget"]["bible"]):
        attention.append(
            f"bible.md 가 {bible_len}자로 권장 {novel.config['pack']['budget']['bible']}자를 넘습니다."
        )
    caches = caches_current(novel, result)
    index = index_current(novel, result)
    if not caches:
        attention.append("캐시가 기록과 다름 → 다음 실행에서 자동 복구(계속되면 `novel.py repair`)")
    if not index:
        if (novel.index_home / ".memtomem" / "config.json").is_file():
            try:
                mm = MM(novel)
                cause = (
                    "" if mm.available else f" — {mm.reason}, novel.toml [index] mm_command 확인"
                )
            except KitError as exc:
                cause = f" — {exc}"
            # Without the cause, a cron PATH lacking `mm` reads like a one-off: a manual repair
            # from a shell that has `mm` clears it until the next approval.
            attention.append(
                "색인이 최신이 아님 → 회수가 파일 순위로 대체됨(계속되면 `novel.py repair`)" + cause
            )
        else:
            info.append("memtomem 색인 미설정 — 파일 순위 회수만 사용")
    return {
        "slug": novel.slug,
        "title": novel.title,
        "canon_latest": result.latest,
        "prefix_end": result.prefix_end,
        "target": result.target,
        "target_reason": result.target_reason,
        "pending_drafts": sorted(drafts),
        "work_runs": sorted(runs),
        "generation": result.generation,
        "caches_current": caches,
        "index_current": index,
        "attention": attention,
        "info": info,
    }


# ---------------------------------------------------------------------------
# Registry and Hermes installation
# ---------------------------------------------------------------------------


def hermes_home(arg: str | None) -> Path:
    raw = arg or os.environ.get("HERMES_HOME") or str(Path.home() / ".hermes")
    return Path(raw).expanduser().resolve()


def registry_path(arg: str | None) -> Path:
    if arg:
        return Path(arg).expanduser().resolve()
    if os.environ.get("NOVEL_REGISTRY"):
        return Path(os.environ["NOVEL_REGISTRY"]).expanduser().resolve()
    return hermes_home(None) / "scripts" / "novel-registry.json"


def load_registry(path: Path) -> dict[str, dict[str, str]]:
    if not path.is_file():
        return {}
    data = json.loads(read_text(path))
    novels = data.get("novels", {}) if isinstance(data, dict) else {}
    return {k: v for k, v in novels.items() if isinstance(v, dict) and ID_RE.fullmatch(k)}


def resolve_novel(arg: str | None, registry: Path) -> Novel:
    if arg:
        candidate = Path(arg).expanduser()
        if candidate.is_dir():
            return Novel(candidate)
        novels = load_registry(registry)
        if arg in novels:
            return Novel(Path(novels[arg]["dir"]))
        raise KitError(f"작품을 찾을 수 없습니다: {arg} (폴더 경로나 등록된 slug)")
    if (Path.cwd() / "novel.toml").is_file():
        return Novel(Path.cwd())
    novels = load_registry(registry)
    if len(novels) == 1:
        return Novel(Path(next(iter(novels.values()))["dir"]))
    names = ", ".join(sorted(novels)) or "없음"
    raise KitError(f"작품을 --novel 로 지정하세요. 등록된 작품: {names}")


WRAPPER = """#!/usr/bin/env bash
# Generated by novel.py install-hermes (kit {version}). Re-run install-hermes to change it.
set -u
KIT={kit}
NOVEL={novel}
for py in {python} python3.13 python3.12 python3.11 python3; do
  if command -v "$py" >/dev/null 2>&1 && "$py" -c 'import sys; sys.exit(0 if sys.version_info >= (3, 11) else 1)' 2>/dev/null; then
    exec "$py" "$KIT" {args}
  fi
done
echo "MODE: ERROR"
echo "Python 3.11 이상을 찾지 못했습니다. 아무 파일도 만들거나 고치지 말고 이 오류를 보고하세요."
"""

SKILL = """---
name: novel-desk
description: 연재 소설 데스크. 사용자가 연재 작품의 "N화 확정", "N화 폐기", "연재 상태", "기록 지금", "소설 검색"을 요청할 때 쓴다. novel.py 명령으로만 처리한다.
---
<!-- Generated by novel.py install-hermes. Re-run install-hermes to change it. -->

# 연재 데스크

모든 작업은 아래 명령으로만 한다. 작품 폴더의 파일을 직접 만들거나 고치지 않는다.
`<작품>` 은 등록된 slug 다. 작품이 둘 이상인데 사용자가 어느 작품인지 말하지 않았으면 목록을 보여 주고 물어본다.

- 작품 목록: `{cmd} list`
- 상태: `{cmd} --novel <작품> status`
- 확정: `{cmd} --novel <작품> approve <N>` — 성공하면 이어서 '기록 지금' 을 한다.
- 폐기: `{cmd} --novel <작품> discard <N>`
- 기록 지금: `{cmd} --novel <작품> next --task extract` 를 실행하고, 출력이 `MODE: EXTRACT` 이면 그 지시를 따른다. 아니면 출력 내용을 그대로 보고한다.
- 검색: `{cmd} --novel <작품> search "<질의>"`

확정과 폐기는 되돌리기 어렵다. 작품과 화 번호를 사용자에게 한 번 확인하고 실행한다.
명령이 오류를 내면 메시지를 그대로 보고하고, 파일을 손으로 고쳐 우회하지 않는다.
"""


@contextlib.contextmanager
def registry_lock(path: Path) -> Iterator[None]:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(path.with_name(".novel-registry.lock"), os.O_RDWR | os.O_CREAT, 0o644)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(fd, fcntl.LOCK_UN)
    finally:
        os.close(fd)


def cmd_install_hermes(novel: Novel, home: Path, uninstall: bool, force: bool) -> str:
    """Install or remove one novel's Hermes wiring; never replace a changed file without --force.

    Everything that will be written is checked first, so a refused install replaces no installed
    file (only the registry lock file may appear). An I/O failure after the checks keeps the steps
    already done, and the same command finishes.
    """
    scripts = home / "scripts"
    registry = scripts / "novel-registry.json"
    wrapper = scripts / f"novel-next-{novel.slug}.sh"
    kit = scripts / "novel-kit" / "novel.py"
    source = Path(__file__).resolve()
    common = {
        "version": KIT_VERSION,
        "kit": shlex.quote(str(kit)),
        "python": shlex.quote(sys.executable),
    }
    wrapper_text = WRAPPER.format(
        **common, novel=shlex.quote(str(novel.root)), args='--novel "$NOVEL" next'
    )
    status_text = WRAPPER.format(
        **common,
        novel="''",
        args='--registry "$(dirname "$0")/novel-registry.json" status --all --attention',
    )
    skill_path = home / "skills" / "novel-desk" / "SKILL.md"
    skill_text = SKILL.format(cmd=f"{shlex.quote(sys.executable)} {shlex.quote(str(kit))}")
    lines: list[str] = []
    with registry_lock(registry):
        novels = load_registry(registry)
        current = novels.get(novel.slug)
        same_dir = current is not None and Path(current["dir"]).resolve() == novel.root
        if current is not None and not same_dir and not force:
            raise KitError(
                f"slug '{novel.slug}' 는 다른 폴더에 등록돼 있습니다: {current['dir']} "
                "(이 작품이 맞다면 --force)"
            )
        if uninstall:
            if current is None:
                raise KitError(f"등록되지 않은 작품입니다: {novel.slug}")
            if wrapper.exists() and read_text(wrapper) != wrapper_text and not force:
                raise KitError(f"설치 뒤 바뀐 파일입니다: {wrapper} (--force 로 지우기)")
            novels.pop(novel.slug)
            if wrapper.exists():
                wrapper.unlink()
            atomic_write(
                registry, json.dumps({"novels": novels}, ensure_ascii=False, indent=2) + "\n"
            )
            return (
                f"[{novel.title}] 등록을 해제했습니다. cron job '연재-{novel.slug}' 는 "
                "`hermes cron remove` 로 지우세요."
            )
        plan: list[tuple[Path, bytes, int]] = [
            (kit, source.read_bytes(), 0o644),
            (wrapper, wrapper_text.encode("utf-8"), 0o755),
            (scripts / "novel-status.sh", status_text.encode("utf-8"), 0o755),
            (skill_path, skill_text.encode("utf-8"), 0o644),
        ]
        blocked = []
        # The registry is written last, so a bad shape there must be caught here, not after.
        for path in [*(path for path, _, _ in plan), registry]:
            for ancestor in [*reversed(path.relative_to(home).parents), path]:
                candidate = home / ancestor
                if candidate == path:
                    if candidate.exists() and not candidate.is_file():
                        blocked.append(str(candidate))
                elif candidate.exists() and not candidate.is_dir():
                    blocked.append(str(candidate))
        if blocked:
            raise KitError(
                "설치 경로가 파일·폴더 모양과 맞지 않습니다: "
                + ", ".join(sorted(set(blocked)))
                + " — 설치할 파일은 하나도 바꾸지 않았습니다."
            )
        changed = [
            path
            for path, data, _ in plan
            if path.exists() and path.resolve() != source and path.read_bytes() != data
        ]
        if changed and not force:
            names = ", ".join(str(path) for path in changed)
            raise KitError(
                f"이미 있고 내용이 다른 파일: {names} — 설치할 파일은 하나도 바꾸지 않았습니다. "
                "교체하려면 --force (공용 키트를 바꾸면 등록된 모든 작품에 적용됩니다)."
            )
        # No rollback: every step is an atomic replace (content and mode land together) and a rerun
        # skips what is already in place, so the recovery from a failure here is to run the same
        # command again. Nothing is chmod-ed in place: a linked file would pass that to its target.
        written: list[str] = []
        try:
            for path, data, mode in plan:
                if path.exists() and (path.resolve() == source or path.read_bytes() == data):
                    lines.append(f"그대로: {path}")
                else:
                    atomic_write_bytes(path, data, mode)
                    written.append(str(path))
                    lines.append(f"작성: {path}")
            agents = novel.root / "AGENTS.md"
            if not agents.exists():
                atomic_write(agents, TEMPLATES["AGENTS.md"])
                written.append(str(agents))
                lines.append(f"작성: {agents} (cron --workdir 가 주입하는 가드레일)")
            novels[novel.slug] = {"dir": str(novel.root), "title": novel.title}
            atomic_write(
                registry, json.dumps({"novels": novels}, ensure_ascii=False, indent=2) + "\n"
            )
        except OSError as exc:
            raise KitError(
                f"설치 도중 실패했습니다: {exc}\n이번에 쓴 파일: {', '.join(written) or '없음'}\n"
                "원인을 고친 뒤 같은 명령을 다시 실행하면 남은 단계를 이어서 설치합니다."
            ) from exc
        lines.append(f"등록부: {registry} ({len(novels)}개 작품)")
    prompt = (
        "Script Output 의 MODE 지시만 수행하라. MODE 가 없거나 ERROR 이면 아무 파일도 만들거나 "
        "고치지 말고 그 내용을 그대로 보고하라."
    )
    lines += [
        "",
        "Hermes cron 등록 예시(작품마다 시각을 겹치지 않게 엇갈려 잡으세요):",
        f'hermes cron create "20 3,4 * * *" "{prompt}" --name "연재-{novel.slug}" '
        f'--workdir "{novel.root}" --script novel-next-{novel.slug}.sh --deliver telegram:<내-사용자-ID>',
        'hermes cron create "0 8 * * *" --no-agent --script novel-status.sh --name "연재-상태" '
        "--deliver telegram:<내-사용자-ID>",
    ]
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# init / setup-index / search / misc
# ---------------------------------------------------------------------------

TEMPLATES = {
    "AGENTS.md": """# 연재 작업 규칙

- 이 폴더의 작업은 novel.py 가 출력한 `MODE:` 블록의 지시만 따른다.
- `MODE: ERROR` 이거나 `MODE:` 가 없으면 아무 파일도 만들거나 고치지 말고 내용을 그대로 보고한다.
- canon/, bible.md, cast.toml, next.md, memory/ 는 수정하지 않는다.
- 초안은 지시된 작업 폴더에만 쓰고 publish 명령으로 게시한다.
- 기록(JSON)은 지시된 파일에 쓰고 record 명령으로 제출한다. 원고에 없는 사실을 만들지 않는다.
- 최종 응답의 첫 줄은 [작품 제목] 이다.
""",
    "bible.md": """# 작품 설정집

## 기본
- 제목:
- 장르:
- 시점과 시제: (예: 3인칭 과거형)
- 문체: (예: 짧은 문장, 대사 비중 40%)

## 큰 줄기
- 결말 방향:
- 이번 아크의 목표:

## 인물 설명
- (cast.toml 에 등록한 인물의 나이·목표·말투·비밀)

## 세계관 규칙
-

## 금지·주의
- (예: 잔혹 묘사 수위, 실존 인물 금지)
""",
    "next.md": "",
    "cast.toml": """# 등장인물 등록부. id 는 영소문자로 시작하는 영문·숫자·-·_ (32자 이하).
# 이름과 별칭은 원고에 쓰이는 그대로 적는다(기록 작성과 인물 카드 선택에 쓰인다).
#
# [[cast]]
# id = "seoyeon"
# name = "윤서연"
# aliases = ["서연", "서연이"]
""",
    ".gitignore": """.index/
.novel.lock
.*.md.lock
drafts/.work/
drafts/.trash/
""",
}


def cmd_init(path: Path, slug: str, title: str, width: int) -> str:
    if not ID_RE.fullmatch(slug):
        raise KitError(f"slug 형식 오류({ID_RE.pattern}): {slug!r}")
    root = path.expanduser().resolve()
    root.mkdir(parents=True, exist_ok=True)
    # Before any write: a linked ``memory`` or ``.kit`` would receive the folders and the kit copy.
    check_managed_trees(root)
    created = []
    toml_path = root / "novel.toml"
    if not toml_path.exists():
        title_toml = json.dumps(title or slug, ensure_ascii=False)
        atomic_write(
            toml_path,
            f'[novel]\nslug = "{slug}"\ntitle = {title_toml}\n\n[numbering]\nwidth = {width}\n\n'
            "# 기본값을 바꾸려면 아래 표를 풀어 쓰세요.\n"
            '# [draft]\n# length_hint = "4,000~5,000자"\n# min_chars = 3000\n# max_chars = 9000\n'
            "# [pack]\n# max_chars = 16000\n# recent = 5\n"
            "# [extract]\n# max_attempts = 3\n"
            '# [index]\n# mm_command = ["mm"]\n',
        )
        created.append("novel.toml")
    for name, text in TEMPLATES.items():
        target = root / name
        if not target.exists():
            atomic_write(target, text)
            created.append(name)
    for directory in ("canon", "drafts", "memory/records"):
        (root / directory).mkdir(parents=True, exist_ok=True)
    atomic_write_bytes(root / ".kit" / "novel.py", Path(__file__).resolve().read_bytes())
    Novel(root)
    return f"작품 폴더를 만들었습니다: {root}\n새로 쓴 파일: {', '.join(created) or '없음'}"


def cmd_setup_index(novel: Novel, profile: str, reinit: bool) -> str:
    mm = MM(novel)
    if not mm.available:
        raise KitError(mm.reason)
    with locked(novel):
        if not mm.initialized() or reinit:
            args = ["init", "--non-interactive", "--preset", "minimal", "--mcp", "skip"]
            if profile == "korean":
                args += ["--provider", "onnx", "--tokenizer", "kiwipiepy"]
            done = mm.run(args)
            if done.returncode != 0:
                raise KitError(
                    f"mm init 실패(rc={done.returncode}):\n{done.stderr.strip()[-1500:]}"
                )
        done = mm.run(["status", "--format", "json"])
        if done.returncode != 0:
            raise KitError(f"mm status 실패(rc={done.returncode}):\n{done.stderr.strip()[-800:]}")
        db_path = json.loads(done.stdout)["config"]["db_path"]
        if Path(db_path).resolve() != novel.index_db.resolve():
            raise KitError(f"memtomem 이 다른 DB 를 씁니다: {db_path}")
        result, index_status = repair(novel, fresh_index=True)
    return f"[{novel.title}] 색인 준비 완료({profile}): {novel.index_db} — 상태 {index_status}"


def cmd_search(novel: Novel, query: str, top_k: int) -> str:
    result = fold(novel)
    mm = MM(novel)
    note = ""
    if mm.available and mm.initialized() and index_current(novel, result):
        try:
            done = mm.run(
                ["search", query, "--format", "context", "--top-k", str(top_k), "--no-rerank"]
            )
        except (KitError, OSError, subprocess.TimeoutExpired) as exc:
            # The isolation check runs inside mm.run, so a refusal lands here before mm starts.
            note = f"memtomem 검색 실패: {exc}"
        else:
            if done.returncode == 0:
                return done.stdout.strip() or "(결과 없음)"
            note = f"memtomem 검색 실패: rc={done.returncode}"
    candidates = sorted(result.state.records)
    ranked = recall_from_files(result, [query], candidates)[:top_k]
    if not ranked:
        return f"(결과 없음 — 파일 순위 검색{'; ' + note if note else ''})"
    rows = [f"=== 파일 순위 검색 결과{' (' + note + ')' if note else ''} ==="]
    for number in ranked:
        rec = result.state.records[number]
        rows.append(f"### {number}화 · {flat(rec['title'])}")
        rows += [f"- {line}" for line in recall_excerpt(result.state, number, [query])]
    return "\n".join(rows)


def format_status(report: dict[str, Any], attention_only: bool) -> str:
    if attention_only:
        if not report["attention"]:
            return ""
        return "\n".join([f"[{report['title']}]", *[f"- {a}" for a in report["attention"]]])
    lines = [
        f"[{report['title']}] ({report['slug']})",
        f"- 확정본 최신: {report['canon_latest']}화, 기록 유효 구간: 1~{report['prefix_end']}화",
        f"- 검토 대기 초안: {', '.join(f'{n}화' for n in report['pending_drafts']) or '없음'}",
    ]
    lines += [f"- 주의: {a}" for a in report["attention"]]
    lines += [f"- 참고: {i}" for i in report["info"]]
    return "\n".join(lines)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="novel.py", description="연재 소설 기억 키트")
    parser.add_argument("--novel", help="작품 폴더 경로 또는 등록된 slug")
    parser.add_argument(
        "--registry", help="작품 등록부 경로(기본: $HERMES_HOME/scripts/novel-registry.json)"
    )
    sub = parser.add_subparsers(dest="command", required=True)
    init = sub.add_parser("init", help="작품 폴더 만들기")
    init.add_argument("path")
    init.add_argument("--slug", required=True)
    init.add_argument("--title", default="")
    init.add_argument("--width", type=int, default=4)
    setup = sub.add_parser("setup-index", help="작품 전용 memtomem 저장소 준비")
    setup.add_argument("--profile", choices=("korean", "minimal"), default="korean")
    setup.add_argument("--reinit", action="store_true")
    install = sub.add_parser("install-hermes", help="Hermes 스크립트·스킬 설치")
    install.add_argument("--hermes-home")
    install.add_argument("--uninstall", action="store_true")
    install.add_argument("--force", action="store_true")
    sub.add_parser("list", help="등록된 작품 목록")
    nxt = sub.add_parser("next", help="cron 사전 스크립트: 이번 실행의 작업 하나")
    nxt.add_argument("--task", choices=("extract", "draft"))
    publish = sub.add_parser("publish", help="작업 폴더의 초안 게시")
    publish.add_argument("--run", required=True)
    for name, text in (
        ("approve", "초안 확정"),
        ("discard", "초안 폐기"),
        ("reset-failures", "기록 보류 해제"),
    ):
        cmd = sub.add_parser(name, help=text)
        cmd.add_argument("number", type=int)
    record = sub.add_parser("record", help="화별 기록 제출")
    record.add_argument("number", type=int)
    record.add_argument("file")
    record.add_argument("--expect", required=True)
    status = sub.add_parser("status", help="상태 보기")
    status.add_argument("--json", action="store_true")
    status.add_argument("--attention", action="store_true")
    status.add_argument("--all", action="store_true")
    search = sub.add_parser("search", help="과거 기록·원고 검색")
    search.add_argument("query")
    search.add_argument("--top-k", type=int, default=8)
    repair_cmd = sub.add_parser("repair", help="캐시·색인 복구")
    repair_cmd.add_argument("--fresh", action="store_true")
    return parser


def run(argv: list[str]) -> tuple[int, str, str]:
    """Execute one command; return (exit code, stdout, stderr)."""
    args = build_parser().parse_args(argv)
    registry = registry_path(args.registry)
    if args.command == "next":
        try:
            novel = resolve_novel(args.novel, registry)
            out, err = cmd_next(novel, args.task)
            return 0, out, err
        except Exception as exc:  # the cron agent must get an instruction, not a traceback
            detail = "".join(traceback.format_exception_only(type(exc), exc)).strip()
            return 0, task_error(detail), traceback.format_exc()
    try:
        if args.command == "init":
            return 0, cmd_init(Path(args.path), args.slug, args.title, args.width) + "\n", ""
        if args.command == "list":
            novels = load_registry(registry)
            rows = [
                f"- {slug}: {v.get('title', '')} ({v.get('dir', '')})"
                for slug, v in sorted(novels.items())
            ]
            return 0, ("\n".join(rows) or "(등록된 작품 없음)") + "\n", ""
        if args.command == "status" and args.all:
            outputs = []
            for slug, entry in sorted(load_registry(registry).items()):
                try:
                    report = status_report(Novel(Path(entry["dir"])))
                except KitError as exc:
                    report = {
                        "title": entry.get("title", slug),
                        "attention": [str(exc)],
                        "slug": slug,
                    }
                    if not args.attention:
                        outputs.append(f"[{report['title']}] 오류: {exc}")
                        continue
                text = (
                    json.dumps(report, ensure_ascii=False)
                    if args.json
                    else format_status(report, args.attention)
                )
                if text:
                    outputs.append(text)
            return 0, ("\n\n".join(outputs) + "\n") if outputs else "", ""
        novel = resolve_novel(args.novel, registry)
        if args.command == "setup-index":
            return 0, cmd_setup_index(novel, args.profile, args.reinit) + "\n", ""
        if args.command == "install-hermes":
            home = hermes_home(args.hermes_home)
            return 0, cmd_install_hermes(novel, home, args.uninstall, args.force) + "\n", ""
        if args.command == "publish":
            return 0, cmd_publish(novel, args.run) + "\n", ""
        if args.command == "approve":
            return 0, cmd_approve(novel, args.number) + "\n", ""
        if args.command == "discard":
            return 0, cmd_discard(novel, args.number) + "\n", ""
        if args.command == "reset-failures":
            with locked(novel):
                novel.clear_failures(args.number)
            return 0, f"[{novel.title}] {args.number}화 기록 보류를 해제했습니다.\n", ""
        if args.command == "record":
            return 0, cmd_record(novel, args.number, Path(args.file), args.expect) + "\n", ""
        if args.command == "status":
            report = status_report(novel)
            if args.json:
                return 0, json.dumps(report, ensure_ascii=False, indent=2) + "\n", ""
            text = format_status(report, args.attention)
            return 0, (text + "\n") if text else "", ""
        if args.command == "search":
            return 0, cmd_search(novel, args.query, args.top_k) + "\n", ""
        if args.command == "repair":
            with locked(novel):
                result, index_status = repair(novel, fresh_index=args.fresh)
            return (
                0,
                f"[{novel.title}] 복구 완료: 유효 구간 1~{result.prefix_end}화, 색인 {index_status}\n",
                "",
            )
    except KitError as exc:
        return 1, "", f"오류: {exc}\n"
    raise AssertionError(f"unhandled command {args.command}")


def main() -> int:
    code, out, err = run(sys.argv[1:])
    if out:
        sys.stdout.write(out)
    if err:
        sys.stderr.write(err)
    return code


if __name__ == "__main__":
    sys.exit(main())
