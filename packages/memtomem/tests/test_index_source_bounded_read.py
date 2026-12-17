"""An index pass reads its source without waiting on a named pipe, and within the limit (#3844).

``_index_file`` judges a source by ``stat`` and then reads it while the
caller holds the source's locks. Another process can replace the path, or grow
the file, in between: a blocking open of a named pipe waited for a writer that
never comes, and a file grown past the size limit was read whole. The two later
reads that ask whether the source still holds the indexed text had the same
shape, one of them on the event loop inside the write transaction.

A regressed read never returns, so the pipe tests keep a thread opening the pipe
for writing: a blocked reader is released and the test fails on the recorded
rescue instead of hanging the run.
"""

from __future__ import annotations

import errno
import os
import sys
from pathlib import Path
from unittest.mock import AsyncMock

import pytest

import memtomem.indexing.engine as engine_mod
from memtomem.errors import RetryableError
from memtomem.storage.sqlite_helpers import norm_path, resolve_path
from memtomem.tools.memory_writer import WrittenSource, read_pre_image
from test_pre_image_bounded_read import _release_a_blocked_reader, needs_fifo

_NOTE = "# Note\n\n## Plans\n\nalpha falcon body\n"
_EDITED = "# Note\n\n## Plans\n\nalpha falcon edited\n"


def _vectors(texts, **_):
    return [[0.1] * 1024 for _ in texts]


@pytest.fixture
def engine(components):
    """A real store with a stub embedder of positive dimension (receipts need vectors)."""
    embedder = AsyncMock()
    embedder.embed_texts = AsyncMock(side_effect=_vectors)
    embedder.dimension = 1024
    components.index_engine._embedder = embedder
    return components.index_engine


class _Pipes:
    """Puts a named pipe at a path, and records any read that had to be rescued from it."""

    def __init__(self) -> None:
        self._guards: list = []
        self.rescues: list[list[int]] = []

    def put(self, path: Path) -> None:
        path.unlink()
        os.mkfifo(path)
        guard = _release_a_blocked_reader(path)
        self.rescues.append(guard.__enter__())
        self._guards.append(guard)

    def waited(self) -> bool:
        return any(self.rescues)

    def close(self) -> None:
        for guard in self._guards:
            guard.__exit__(None, None, None)


@pytest.fixture
def pipes():
    made = _Pipes()
    yield made
    made.close()


def _after_the_stat(monkeypatch, act) -> list[Path]:
    """Run *act()* between a pass's locked ``stat`` and its read; returns the calls seen.

    The exclusion guard sits between the two. ``index_file`` also asks
    ``is_excluded`` before the ``stat``; only the guard passes ``walk_root``.
    """
    seen: list[Path] = []
    real = engine_mod._path_is_excluded

    def excluded(file_path, *args, **kwargs):
        answer = real(file_path, *args, **kwargs)
        if "walk_root" in kwargs:
            seen.append(file_path)
            if len(seen) == 1:
                act()
        return answer

    monkeypatch.setattr(engine_mod, "_path_is_excluded", excluded)
    return seen


def _as_the_stat_returns(monkeypatch, path: Path, act) -> list[Path]:
    """Run *act()* once the pass's locked ``stat`` of *path* has its answer; returns the calls."""
    seen: list[Path] = []
    real = Path.stat

    def stat(self, *args, **kwargs):
        result = real(self, *args, **kwargs)
        if not seen and self == path and sys._getframe(1).f_code.co_name == "_index_file":
            seen.append(self)
            act()
        return result

    monkeypatch.setattr(Path, "stat", stat)
    return seen


def _before(monkeypatch, engine, name: str, act) -> list[Path]:
    """Run *act()* before the engine's *name* seam, once; returns the calls seen."""
    seen: list[Path] = []
    real = getattr(engine, name)

    async def seam(file_path):
        seen.append(file_path)
        if len(seen) == 1:
            act()
        return await real(file_path)

    monkeypatch.setattr(engine, name, seam)
    return seen


def _key(source: Path | str) -> str:
    """The stored key: a ``str`` is one already taken, and is not resolved again."""
    return source if isinstance(source, str) else norm_path(source)


def _rows(storage, source: Path | str) -> list[str]:
    return [
        row[0]
        for row in storage._get_db()
        .execute("SELECT content FROM chunks WHERE source_file=? ORDER BY content", (_key(source),))
        .fetchall()
    ]


def _reason(storage, source: Path | str) -> str | None:
    row = (
        storage._get_db()
        .execute("SELECT reason FROM held_sources WHERE source_file=?", (_key(source),))
        .fetchone()
    )
    return row[0] if row else None


async def _indexed(engine, path: Path, text: str = _NOTE) -> list[str]:
    path.write_bytes(text.encode("utf-8"))
    stats = await engine.index_file(path)
    assert not stats.errors, stats.errors
    assert stats.indexed_chunks > 0
    rows = _rows(engine._storage, path)
    assert rows
    return rows


def _as_crlf(path: Path) -> None:
    """More bytes, the same text: only the size limit can tell the difference."""
    path.write_bytes(path.read_bytes().replace(b"\n", b"\r\n"))


# ── the read after the stat ──────────────────────────────────────────────


@needs_fifo
@pytest.mark.parametrize(
    ("linked", "at_once"),
    [
        pytest.param(False, False, id="pipe"),
        pytest.param(True, False, marks=pytest.mark.requires_symlinks, id="link-to-a-pipe"),
        pytest.param(
            True, True, marks=pytest.mark.requires_symlinks, id="link-as-the-stat-returns"
        ),
    ],
)
async def test_a_pipe_put_after_the_stat_is_not_waited_for(
    components, engine, memory_dir, monkeypatch, pipes, tmp_path, linked, at_once
):
    path = memory_dir / "a.md"
    rows = await _indexed(engine, path)
    key = norm_path(path)

    def swap() -> None:
        if not linked:
            pipes.put(path)
            return
        elsewhere = tmp_path / "elsewhere"
        elsewhere.write_bytes(b"")
        pipes.put(elsewhere)
        path.unlink()
        path.symlink_to(elsewhere)

    if at_once:
        seen = _as_the_stat_returns(monkeypatch, path, swap)
    else:
        seen = _after_the_stat(monkeypatch, swap)

    stats = await engine.index_file(path)

    assert not pipes.waited()
    assert len(seen) == 1
    assert (stats.indexed_chunks, stats.deleted_chunks, stats.errors) == (0, 0, ())
    # By the stored key: after the swap the path may name something else.
    assert _rows(components.storage, key) == rows
    assert _reason(components.storage, key) == "source_missing"


@pytest.mark.parametrize("written", [False, True], ids=["by-path", "written-source"])
async def test_a_file_grown_past_the_limit_after_the_stat_is_not_indexed(
    components, engine, memory_dir, monkeypatch, written
):
    path = memory_dir / "a.md"
    rows = await _indexed(engine, path)
    kwargs = {}
    if written:
        source = WrittenSource(resolve_path(path), read_pre_image(path).identity)
        kwargs = {"lock_held": True, "written_source": source}
    monkeypatch.setattr(engine_mod, "_MAX_INDEX_FILE_BYTES", 200)

    def grow() -> None:
        with open(path, "ab") as f:
            f.write(b"\ngrown " * 100)

    seen = _after_the_stat(monkeypatch, grow)

    stats = await engine.index_file(path, force=True, **kwargs)

    assert len(seen) == 1
    assert stats.errors == ("a.md: file too large (0MB, max 0MB)",)
    assert stats.indexed_chunks == 0
    assert _rows(components.storage, path) == rows


async def test_the_text_that_failed_to_decode_is_the_text_indexed(
    components, engine, memory_dir, monkeypatch
):
    """One read: replacing invalid bytes does not open the source a second time."""
    path = memory_dir / "a.md"
    path.write_bytes(b"# Note\n\nfirst \xff generation\n")
    real_warning, real_open = engine_mod.logger.warning, os.open
    rewritten: list[str] = []
    opens: list[str] = []
    opened_by_then: list[int] = []
    judged: list[str] = []

    def warning(message, *args):
        if message.startswith("Non-UTF-8 content"):
            path.write_bytes(b"# Note\n\nsecond generation\n")
            rewritten.append(message)
        real_warning(message, *args)

    def counted_open(target, *args, **kwargs):
        if isinstance(target, (str, os.PathLike)) and os.fspath(target) == str(path):
            opens.append(str(target))
        return real_open(target, *args, **kwargs)

    class _Judged(Exception):
        pass

    def gate(_path, content):
        judged.append(content)
        opened_by_then.append(len(opens))
        raise _Judged

    monkeypatch.setattr(engine_mod.logger, "warning", warning)
    monkeypatch.setattr(engine, "_gate_inputs", gate)
    monkeypatch.setattr(os, "open", counted_open)

    with pytest.raises(_Judged):
        await engine.index_file(path)

    assert len(rewritten) == 1
    assert judged == ["# Note\n\nfirst \ufffd generation\n"]
    assert opened_by_then == [1]


# ── the reads that ask whether the source still holds the indexed text ───


@needs_fifo
async def test_a_pipe_put_before_the_receipt_check_is_not_waited_for(
    components, engine, memory_dir, monkeypatch, pipes
):
    path = memory_dir / "a.md"
    rows = await _indexed(engine, path)
    seen = _before(monkeypatch, engine, "_validate_source_commit", lambda: pipes.put(path))

    with pytest.raises(RetryableError, match="during receipt validation"):
        await engine.index_file(path)

    assert not pipes.waited()
    assert len(seen) == 1
    assert _rows(components.storage, path) == rows


async def test_a_file_past_the_limit_at_the_receipt_check_is_not_a_hit(
    components, engine, memory_dir, monkeypatch
):
    path = memory_dir / "a.md"
    rows = await _indexed(engine, path)
    monkeypatch.setattr(engine_mod, "_MAX_INDEX_FILE_BYTES", path.stat().st_size)
    seen = _before(monkeypatch, engine, "_validate_source_commit", lambda: _as_crlf(path))

    with pytest.raises(RetryableError, match="during receipt validation"):
        await engine.index_file(path)

    assert len(seen) == 1
    assert _rows(components.storage, path) == rows


@needs_fifo
async def test_a_pipe_put_before_the_commit_check_is_not_waited_for(
    components, engine, memory_dir, monkeypatch, pipes
):
    path = memory_dir / "a.md"
    rows = await _indexed(engine, path)
    path.write_bytes(_EDITED.encode("utf-8"))
    seen = _before(monkeypatch, engine, "_record_source_commit", lambda: pipes.put(path))

    with pytest.raises(RetryableError, match="changed while indexing"):
        await engine.index_file(path)

    assert not pipes.waited()
    assert len(seen) == 1
    assert _rows(components.storage, path) == rows


async def test_a_file_past_the_limit_at_the_commit_check_rolls_the_write_back(
    components, engine, memory_dir, monkeypatch
):
    path = memory_dir / "a.md"
    rows = await _indexed(engine, path)
    path.write_bytes(_EDITED.encode("utf-8"))
    monkeypatch.setattr(engine_mod, "_MAX_INDEX_FILE_BYTES", path.stat().st_size)
    seen = _before(monkeypatch, engine, "_record_source_commit", lambda: _as_crlf(path))

    with pytest.raises(RetryableError, match="changed while indexing"):
        await engine.index_file(path)

    assert len(seen) == 1
    assert _rows(components.storage, path) == rows


# ── the reader ───────────────────────────────────────────────────────────


def _read_by_path(path: Path) -> None:
    engine_mod._read_source_bytes(path)


def _read_by_descriptor(path: Path) -> None:
    opened = open(path, "rb")
    try:
        engine_mod._opened_text(opened, path.name)
    finally:
        assert opened.closed


@pytest.mark.parametrize("read", [_read_by_path, _read_by_descriptor], ids=["path", "descriptor"])
def test_a_file_that_outgrew_its_stat_is_read_no_further_than_the_limit(
    tmp_path, monkeypatch, read
):
    path = tmp_path / "a.md"
    path.write_bytes(b"x" * 300_000)
    limit = 100_000
    taken: list[int] = []
    real_fstat, real_read = os.fstat, os.read

    def stale_fstat(descriptor):
        fields = list(real_fstat(descriptor))
        fields[6] = 0  # st_size
        return os.stat_result(fields)

    def counted_read(descriptor, size):
        block = real_read(descriptor, size)
        taken.append(len(block))
        return block

    with monkeypatch.context() as m:
        m.setattr(engine_mod, "_MAX_INDEX_FILE_BYTES", limit)
        m.setattr(os, "fstat", stale_fstat)
        m.setattr(os, "read", counted_read)
        with pytest.raises(engine_mod._SourceTooLarge):
            read(path)

    assert sum(taken) == limit + 1


def test_a_file_its_stat_already_puts_past_the_limit_is_not_read(tmp_path, monkeypatch):
    path = tmp_path / "a.md"
    path.write_bytes(b"x" * 100)

    def no_read(*_args):
        raise AssertionError("read a file already known to be too large")

    with monkeypatch.context() as m:
        m.setattr(engine_mod, "_MAX_INDEX_FILE_BYTES", 10)
        m.setattr(os, "read", no_read)
        with pytest.raises(engine_mod._SourceTooLarge) as refused:
            engine_mod._read_source_bytes(path)

    assert refused.value.size == 100


# ── what did not change ──────────────────────────────────────────────────


async def test_a_file_at_the_limit_is_indexed(components, engine, memory_dir, monkeypatch):
    path = memory_dir / "a.md"
    path.write_bytes(_NOTE.encode("utf-8"))
    monkeypatch.setattr(engine_mod, "_MAX_INDEX_FILE_BYTES", path.stat().st_size)

    stats = await engine.index_file(path)

    assert not stats.errors
    assert stats.indexed_chunks > 0


async def test_crlf_and_invalid_bytes_are_indexed_as_read_text_gives_them(
    components, engine, memory_dir
):
    path = memory_dir / "a.md"
    path.write_bytes(b"# Note\r\n\r\n## Plans\r\n\r\nalpha \xff falcon\rbody\r\n")

    stats = await engine.index_file(path)

    assert not stats.errors
    (content,) = _rows(components.storage, path)
    assert "alpha \ufffd falcon\nbody" in content
    assert content in path.read_text(encoding="utf-8", errors="replace")


# ── holds after the pass key is taken (#3937) ────────────────────────────


def _after_hold_key(monkeypatch, storage, act) -> list[Path]:
    """Run *act()* right after ``_index_file_locked`` takes ``hold_key``, once."""
    seen: list[Path] = []
    real = storage.source_hold_snapshot

    async def snapshot(source_path, *args, **kwargs):
        generation = await real(source_path, *args, **kwargs)
        if not seen:
            seen.append(source_path)
            act()
        return generation

    monkeypatch.setattr(storage, "source_hold_snapshot", snapshot)
    return seen


def _make_dangling(path: Path, target: Path) -> None:
    path.unlink()
    path.symlink_to(target)


@pytest.mark.requires_symlinks
@pytest.mark.parametrize("when", ["before-stat", "after-stat"])
async def test_a_dangling_link_put_after_the_pass_key_holds_the_source(
    components, engine, memory_dir, monkeypatch, tmp_path, when
):
    path = memory_dir / "a.md"
    rows = await _indexed(engine, path)
    key = norm_path(path)
    missing = tmp_path / "missing.md"

    if when == "before-stat":
        seen = _after_hold_key(
            monkeypatch, components.storage, lambda: _make_dangling(path, missing)
        )
    else:
        seen = _after_the_stat(monkeypatch, lambda: _make_dangling(path, missing))

    stats = await engine.index_file(path, force=True)

    assert len(seen) == 1
    assert (stats.indexed_chunks, stats.deleted_chunks, stats.errors) == (0, 0, ())
    assert _rows(components.storage, key) == rows
    assert _reason(components.storage, key) == "source_missing"
    assert _reason(components.storage, missing) is None
    hits, _ = await components.search_pipeline.search("falcon")
    assert hits == []


@pytest.mark.requires_symlinks
@pytest.mark.parametrize("when", ["before-stat", "after-stat"])
async def test_a_dangling_link_under_retain_missing_dirs_is_held_not_archived(
    components, engine, memory_dir, monkeypatch, tmp_path, when
):
    components.config.indexing.retain_missing_dirs = [memory_dir]
    path = memory_dir / "a.md"
    rows = await _indexed(engine, path)
    key = norm_path(path)
    missing = tmp_path / "missing.md"

    if when == "before-stat":
        seen = _after_hold_key(
            monkeypatch, components.storage, lambda: _make_dangling(path, missing)
        )
    else:
        seen = _after_the_stat(monkeypatch, lambda: _make_dangling(path, missing))

    stats = await engine.index_file(path, force=True)

    assert len(seen) == 1
    assert (stats.indexed_chunks, stats.deleted_chunks, stats.errors) == (0, 0, ())
    assert _rows(components.storage, key) == rows
    assert _reason(components.storage, key) == "source_missing"
    hits, _ = await components.search_pipeline.search("falcon")
    assert hits == []


@pytest.mark.requires_symlinks
@pytest.mark.skipif(sys.platform == "win32", reason="POSIX mode 000 permissions")
async def test_a_link_into_an_unstatable_dir_put_after_the_pass_key_holds_the_source(
    components, engine, memory_dir, monkeypatch, tmp_path
):
    if os.geteuid() == 0:
        pytest.skip("root bypasses mode 000 directory permissions")
    path = memory_dir / "a.md"
    rows = await _indexed(engine, path)
    key = norm_path(path)
    locked_dir = tmp_path / "locked"
    locked_dir.mkdir()
    target = locked_dir / "elsewhere.md"
    target.write_text("# Target\n", encoding="utf-8")

    def swap() -> None:
        locked_dir.chmod(0o000)
        path.unlink()
        path.symlink_to(target)

    seen = _after_hold_key(monkeypatch, components.storage, swap)
    try:
        stats = await engine.index_file(path, force=True)
    finally:
        locked_dir.chmod(0o755)

    assert len(seen) == 1
    assert (stats.indexed_chunks, stats.deleted_chunks, stats.errors) == (0, 0, ())
    assert _rows(components.storage, key) == rows
    assert _reason(components.storage, key) == f"stat_error:{errno.EACCES}"
    assert _reason(components.storage, norm_path(target)) is None
    hits, _ = await components.search_pipeline.search("falcon")
    assert hits == []


@pytest.mark.requires_symlinks
@pytest.mark.skipif(sys.platform == "win32", reason="POSIX mode 000 permissions")
async def test_a_link_to_an_unreadable_file_put_after_the_stat_holds_the_source(
    components, engine, memory_dir, monkeypatch, tmp_path
):
    if os.geteuid() == 0:
        pytest.skip("root bypasses mode 000 file permissions")
    path = memory_dir / "a.md"
    rows = await _indexed(engine, path)
    key = norm_path(path)
    target = tmp_path / "unreadable.md"
    target.write_text("# Target\n", encoding="utf-8")
    target.chmod(0o000)

    def swap() -> None:
        path.unlink()
        path.symlink_to(target)

    seen = _after_the_stat(monkeypatch, swap)
    try:
        stats = await engine.index_file(path, force=True)
    finally:
        target.chmod(0o644)

    assert len(seen) == 1
    assert (stats.indexed_chunks, stats.deleted_chunks, stats.errors) == (0, 0, ())
    assert _rows(components.storage, key) == rows
    assert _reason(components.storage, key) == f"read_error:{errno.EACCES}"
    assert _reason(components.storage, target) is None
    hits, _ = await components.search_pipeline.search("falcon")
    assert hits == []


@pytest.mark.requires_symlinks
async def test_a_written_source_dangling_link_under_retain_missing_dirs_is_held(
    components, engine, memory_dir, monkeypatch, tmp_path
):
    components.config.indexing.retain_missing_dirs = [memory_dir]
    path = memory_dir / "a.md"
    rows = await _indexed(engine, path)
    key = norm_path(path)
    source = WrittenSource(resolve_path(path), read_pre_image(path).identity)
    missing = tmp_path / "missing.md"

    seen = _after_hold_key(monkeypatch, components.storage, lambda: _make_dangling(path, missing))

    stats = await engine.index_file(path, force=True, lock_held=True, written_source=source)

    assert len(seen) == 1
    assert (stats.indexed_chunks, stats.deleted_chunks, stats.errors) == (0, 0, ())
    assert _rows(components.storage, key) == rows
    assert _reason(components.storage, key) == "source_missing"
    hits, _ = await components.search_pipeline.search("falcon")
    assert hits == []


@pytest.mark.requires_symlinks
@pytest.mark.parametrize("stage", ["stat", "read"])
async def test_an_os_error_on_a_relinked_path_holds_the_pass_key(
    components, engine, memory_dir, monkeypatch, tmp_path, stage
):
    path = memory_dir / "a.md"
    rows = await _indexed(engine, path)
    key = norm_path(path)
    target = tmp_path / "other.md"
    target.write_text("# Other\n", encoding="utf-8")

    def swap() -> None:
        path.unlink()
        path.symlink_to(target)

    if stage == "stat":
        _after_hold_key(monkeypatch, components.storage, swap)
        real_stat = Path.stat

        def failing_stat(self, *args, **kwargs):
            if self == path:
                raise OSError(errno.EIO, "stale mount")
            return real_stat(self, *args, **kwargs)

        monkeypatch.setattr(Path, "stat", failing_stat)
        expected_reason = f"stat_error:{errno.EIO}"
    else:
        _after_the_stat(monkeypatch, swap)
        real_read = engine_mod._read_source_bytes

        def failing_read(source, **kwargs):
            if source == path:
                raise OSError(errno.EIO, "stale mount")
            return real_read(source, **kwargs)

        monkeypatch.setattr(engine_mod, "_read_source_bytes", failing_read)
        expected_reason = f"read_error:{errno.EIO}"

    stats = await engine.index_file(path, force=True)

    assert (stats.indexed_chunks, stats.deleted_chunks, stats.errors) == (0, 0, ())
    assert _rows(components.storage, key) == rows
    assert _reason(components.storage, key) == expected_reason
    assert _reason(components.storage, target) is None
