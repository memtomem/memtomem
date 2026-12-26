"""A keyed write's refusal before the idempotency claim reads the ledger (#3984).

``_mem_add_core`` and ``mem_batch_add`` answer their refusals before they take
the claim, so a refusal never has to release one. The claim is also what tells
a same-key call aimed at *another* file that the key is held. A refusal
answered between the fast-path lookup and the claim therefore read the ledger
again: "in progress" while the key is pending, the replay once it completed,
and the refusal itself only when the key is free.
"""

from __future__ import annotations

import ast
import asyncio
import inspect
import textwrap
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable
from unittest.mock import AsyncMock

import pytest

from helpers import StubCtx, append_judged
from memtomem import privacy
from memtomem.errors import SchemaDowngradeError, StorageError
from memtomem.memory_scope import MemoryScopeError, day_file_name
from memtomem.server.context import AppContext
from memtomem.server.tools import memory_crud
from memtomem.server.tools.memory_crud import (
    _REPLAY_MARKER,
    _idempotency_in_progress_error,
    _mem_add_core,
    mem_add,
    mem_batch_add,
)

# Single-pattern secret sample, as in test_idempotency.py.
_SECRET = "Notes on token: sk-" + "a" * 30
_KEY = "k"
_IN_PROGRESS = _idempotency_in_progress_error(_KEY)


@pytest.fixture(autouse=True)
def _reset_privacy_counters():
    privacy.reset_for_tests()
    yield
    privacy.reset_for_tests()


def _files(root: Path) -> dict[str, bytes]:
    """Every Markdown file under ``root`` (links included, as links), by path."""
    return {
        str(p.relative_to(root)): (
            f"-> {p.readlink()}".encode() if p.is_symlink() else p.read_bytes()
        )
        for p in sorted(root.rglob("*.md"))
    }


def _ledger_rows(comp, tool: str) -> list[tuple[str, str | None]]:
    return (
        comp.storage._get_db()
        .execute("SELECT key, result FROM idempotency_ledger WHERE tool = ?", (tool,))
        .fetchall()
    )


class _OwnedWriter:
    """Another task owns ``storage.transaction()`` between ``start`` and ``stop``."""

    def __init__(self, comp) -> None:
        self._comp = comp
        self._entered = asyncio.Event()
        self._release = asyncio.Event()
        self._task: asyncio.Task | None = None

    async def _own(self) -> None:
        async with self._comp.storage.transaction():
            self._entered.set()
            await self._release.wait()

    async def start(self) -> None:
        self._task = asyncio.create_task(self._own())
        try:
            async with asyncio.timeout(5):
                while not self._entered.is_set():
                    if self._task.done():
                        self._task.result()  # the owner's own failure, if it raised
                        raise AssertionError("the owner ended before it owned the writer")
                    await asyncio.sleep(0)
        except BaseException:
            self._task.cancel()
            await asyncio.gather(self._task, return_exceptions=True)
            raise

    async def stop(self) -> None:
        self._release.set()
        if self._task is not None:
            await self._task


# ── Storage: idempotency_peek ───────────────────────────────────────────────


class TestIdempotencyPeek:
    @pytest.mark.asyncio
    async def test_absent_pending_completed(self, bm25_only_components):
        comp, _ = bm25_only_components
        assert await comp.storage.idempotency_peek("mem_add", "k") == ("absent", None)
        await comp.storage.idempotency_claim("mem_add", "k")
        assert await comp.storage.idempotency_peek("mem_add", "k") == ("pending", None)
        await comp.storage.idempotency_complete("mem_add", "k", "R")
        assert await comp.storage.idempotency_peek("mem_add", "k") == ("completed", "R")
        # Keyed by (tool, key), like the claim.
        assert await comp.storage.idempotency_peek("mem_batch_add", "k") == ("absent", None)

    @pytest.mark.asyncio
    async def test_an_expired_row_is_absent_and_left_in_place(self, bm25_only_components):
        comp, _ = bm25_only_components
        await comp.storage.idempotency_claim("mem_add", "old", ttl_s=-1)
        assert await comp.storage.idempotency_peek("mem_add", "old") == ("absent", None)
        # A read: the purge stays the claim's.
        assert _ledger_rows(comp, "mem_add") == [("old", None)]

    @pytest.mark.asyncio
    async def test_a_row_expiring_now_is_held_as_the_claim_sees_it(
        self, bm25_only_components, monkeypatch
    ):
        comp, _ = bm25_only_components
        now = "2026-12-09T00:00:00+00:00"
        db = comp.storage._get_db()
        db.execute(
            "INSERT INTO idempotency_ledger (tool, key, result, created_at, expires_at) "
            "VALUES ('mem_add', 'edge', NULL, ?, ?)",
            (now, now),
        )
        db.commit()
        monkeypatch.setattr(type(comp.storage), "_now_iso", staticmethod(lambda: now))
        assert await comp.storage.idempotency_peek("mem_add", "edge") == ("pending", None)
        # The claim purges only ``expires_at < now``: it sees the same row.
        assert await comp.storage.idempotency_claim("mem_add", "edge") == ("pending", None)

    @pytest.mark.asyncio
    async def test_another_tasks_transaction_answers_unknown_at_once(self, bm25_only_components):
        comp, _ = bm25_only_components
        await comp.storage.idempotency_claim("mem_add", "k")
        owner = _OwnedWriter(comp)
        await owner.start()
        try:
            # A wait for the owner would run into this timeout.
            async with asyncio.timeout(1):
                assert await comp.storage.idempotency_peek("mem_add", "k") == ("unknown", None)
        finally:
            await owner.stop()
        assert await comp.storage.idempotency_peek("mem_add", "k") == ("pending", None)

    @pytest.mark.asyncio
    async def test_the_callers_own_transaction_answers_unknown(self, bm25_only_components):
        comp, _ = bm25_only_components
        async with comp.storage.transaction():
            assert await comp.storage.idempotency_peek("mem_add", "k") == ("unknown", None)

    @pytest.mark.asyncio
    async def test_an_unowned_open_transaction_answers_unknown(self, bm25_only_components):
        comp, _ = bm25_only_components
        db = comp.storage._get_db()
        db.execute("BEGIN")
        db.execute(
            "INSERT INTO idempotency_ledger (tool, key, result, created_at, expires_at) "
            "VALUES ('mem_add', 'uncommitted', 'R', '2026-01-01', '2999-01-01')"
        )
        try:
            assert await comp.storage.idempotency_peek("mem_add", "uncommitted") == (
                "unknown",
                None,
            )
        finally:
            db.rollback()


# ── The tools: every pre-claim refusal ──────────────────────────────────────


@dataclass
class _Arranged:
    kwargs: dict[str, Any]
    expect: str  # a substring of the refusal itself
    after: Callable[[], None] = lambda: None  # extra checks once the call returned


@dataclass(frozen=True)
class _Case:
    name: str
    arrange: Callable[[Any, Path, Path, pytest.MonkeyPatch], _Arranged]
    effect_reported: bool = False
    core_only: bool = False


def _seed_file(path: Path, text: str = "seed entry body") -> None:
    append_judged(path, text, title=None, tags=[])


def _pre_acquire_read_only(comp, mem_dir, tmp_path, monkeypatch) -> _Arranged:
    monkeypatch.setattr(comp.index_engine, "is_read_only_source", lambda path: True)
    return _Arranged({"file": "t.md"}, "read_only_target")


def _in_lock_read_only(comp, mem_dir, tmp_path, monkeypatch) -> _Arranged:
    calls: list[Path] = []

    def read_only(path):
        calls.append(path)
        return len(calls) > 1  # the pre-acquire check passes, the in-lock one refuses

    monkeypatch.setattr(comp.index_engine, "is_read_only_source", read_only)

    def after() -> None:
        assert len(calls) == 2, calls

    return _Arranged({"file": "t.md"}, "read_only_target", after)


def _excluded(comp, mem_dir, tmp_path, monkeypatch) -> _Arranged:
    monkeypatch.setattr(comp.index_engine, "is_excluded", lambda path: True)
    return _Arranged({"file": "t.md"}, "source_excluded")


def _retarget_error(comp, mem_dir, tmp_path, monkeypatch) -> _Arranged:
    def raises(*_a, **_k):
        raise MemoryScopeError("retarget-refused")

    monkeypatch.setattr(memory_crud, "_day_file_retarget", raises)
    return _Arranged({"file": "t.md"}, "retarget-refused")


def _retarget_exhausted(comp, mem_dir, tmp_path, monkeypatch) -> _Arranged:
    count = iter(range(1000))

    def always(*_a, target, **_k):
        return target.parent / f"retarget-{next(count)}.md"

    monkeypatch.setattr(memory_crud, "_day_file_retarget", always)
    return _Arranged({"file": "t.md"}, memory_crud.NS_RETARGET_EXHAUSTED_ERROR)


def _namespace_mix(comp, mem_dir, tmp_path, monkeypatch) -> _Arranged:
    held = mem_dir / "held.md"
    _seed_file(held)

    async def index() -> None:
        await comp.index_engine.index_file(held, namespace="aaa", ingress_guarded=True)

    return _Arranged(
        {"file": "held.md", "namespace": "bbb", "_before": index},
        "already holds namespace(s) 'aaa'; this write resolves to namespace 'bbb'",
    )


def _preflight_stub(comp, mem_dir, tmp_path, monkeypatch) -> _Arranged:
    async def refusal(*_a, **_k):
        return "Error: preflight-refused", None

    monkeypatch.setattr(memory_crud, "_preflight_refusal", refusal)
    return _Arranged({"file": "t.md"}, "preflight-refused")


def _new_file_only(comp, mem_dir, tmp_path, monkeypatch) -> _Arranged:
    _seed_file(mem_dir / "t.md")
    return _Arranged({"file": "t.md", "new_file_only": True}, "already exists")


def _size(comp, mem_dir, tmp_path, monkeypatch) -> _Arranged:
    monkeypatch.setattr(memory_crud, "append_size_refusal", lambda *_a: "size-refused")
    return _Arranged({"file": "t.md"}, "size-refused")


def _explicit_file_link(comp, mem_dir, tmp_path, monkeypatch) -> _Arranged:
    real = mem_dir / "real.md"
    _seed_file(real)
    link = mem_dir / "link.md"
    try:
        link.symlink_to(real)
    except OSError as exc:  # Windows without symlink privilege
        pytest.skip(f"cannot create symlink: {exc}")
    return _Arranged({"file": "link.md"}, "must be spelled as the path it resolves to")


def _day_file_link(comp, mem_dir, tmp_path, monkeypatch) -> _Arranged:
    outside = tmp_path / "outside"
    outside.mkdir()
    _seed_file(outside / "elsewhere.md")
    today = datetime.now(timezone.utc)
    # The tool reads the date itself: link the next day's file too, for a call
    # that runs past midnight.
    for day in (today, today + timedelta(days=1)):
        name = day_file_name(
            "aaa", comp.config.namespace.default_namespace, date_str=day.strftime("%Y-%m-%d")
        )
        try:
            (mem_dir / name).symlink_to(outside / "elsewhere.md")
        except OSError as exc:
            pytest.skip(f"cannot create symlink: {exc}")
    return _Arranged(
        {"file": None, "namespace": "aaa"}, "which is not in the user memory directory"
    )


def _privacy_guard(comp, mem_dir, tmp_path, monkeypatch) -> _Arranged:
    return _Arranged({"file": "t.md", "content": _SECRET}, "privacy pattern")


CASES = [
    _Case("pre_acquire_read_only", _pre_acquire_read_only),
    _Case("in_lock_read_only", _in_lock_read_only),
    _Case("excluded", _excluded),
    _Case("retarget_error", _retarget_error),
    _Case("retarget_exhausted", _retarget_exhausted),
    _Case("namespace_mix", _namespace_mix),
    _Case("preflight", _preflight_stub, effect_reported=True),
    _Case("new_file_only", _new_file_only, core_only=True),
    _Case("size", _size),
    _Case("explicit_file_link", _explicit_file_link),
    _Case("day_file_link", _day_file_link),
    _Case("privacy_guard", _privacy_guard),
]
TOOLS = ("mem_add", "mem_batch_add")
PARAMS = [
    pytest.param(tool, case, id=f"{tool}-{case.name}")
    for tool in TOOLS
    for case in CASES
    if not (case.core_only and tool == "mem_batch_add")
]


async def _call(tool: str, ctx, kwargs: dict[str, Any], key: str | None) -> str:
    kwargs = dict(kwargs)
    before = kwargs.pop("_before", None)
    if before is not None:
        await before()
    content = kwargs.pop("content", "a fresh entry body")
    if tool == "mem_add":
        result, stats = await _mem_add_core(
            content=content,
            title="T",
            tags=None,
            file=kwargs.pop("file"),
            namespace=kwargs.pop("namespace", None),
            template=None,
            ctx=ctx,
            idempotency_key=key,
            event_type="add",
            **kwargs,
        )
        assert stats is None, result
        return result
    return await mem_batch_add(  # type: ignore[arg-type]
        entries=[{"key": "T", "value": content}],
        file=kwargs.pop("file"),
        namespace=kwargs.pop("namespace", None),
        idempotency_key=key,
        ctx=ctx,
        **kwargs,
    )


async def _unreadable_ledger(*_a, **_k):
    raise StorageError("ledger unreadable")


def _ctx(comp):
    return StubCtx(AppContext.from_components(comp))


class TestPreClaimRefusalReadsTheLedger:
    @pytest.mark.asyncio
    @pytest.mark.parametrize(("tool", "case"), PARAMS)
    async def test_a_free_key_gets_the_refusal(
        self, bm25_only_components, tmp_path, monkeypatch, tool, case
    ):
        comp, mem_dir = bm25_only_components
        arranged = case.arrange(comp, mem_dir, tmp_path, monkeypatch)
        result = await _call(tool, _ctx(comp), arranged.kwargs, _KEY)
        assert arranged.expect in result, result
        assert "in progress" not in result and _REPLAY_MARKER not in result, result
        arranged.after()
        assert _ledger_rows(comp, tool) == []

    @pytest.mark.asyncio
    @pytest.mark.parametrize(("tool", "case"), PARAMS)
    async def test_a_pending_key_answers_in_progress(
        self, bm25_only_components, tmp_path, monkeypatch, tool, case
    ):
        comp, mem_dir = bm25_only_components
        # Call A, mid-write on another file, holds the key.
        assert await comp.storage.idempotency_claim(tool, _KEY) == ("won", None)
        claim = AsyncMock(wraps=comp.storage.idempotency_claim)
        monkeypatch.setattr(comp.storage, "idempotency_claim", claim)
        arranged = case.arrange(comp, mem_dir, tmp_path, monkeypatch)
        before = _files(tmp_path)

        result = await _call(tool, _ctx(comp), arranged.kwargs, _KEY)

        assert _files(tmp_path) == before
        if case.effect_reported:
            assert result.startswith(_IN_PROGRESS + "\n\nAlso: "), result
            assert arranged.expect in result, result
        else:
            assert result == _IN_PROGRESS
        arranged.after()
        claim.assert_not_called()
        assert _ledger_rows(comp, tool) == [(_KEY, None)]

    @pytest.mark.asyncio
    @pytest.mark.parametrize(("tool", "case"), PARAMS)
    async def test_a_key_completed_after_the_fast_path_replays(
        self, bm25_only_components, tmp_path, monkeypatch, tool, case
    ):
        comp, mem_dir = bm25_only_components
        await comp.storage.idempotency_claim(tool, _KEY)
        await comp.storage.idempotency_complete(tool, _KEY, "RESULT-A")
        # A completed after this call's fast-path lookup missed.
        monkeypatch.setattr(comp.storage, "idempotency_get", AsyncMock(return_value=None))
        arranged = case.arrange(comp, mem_dir, tmp_path, monkeypatch)

        result = await _call(tool, _ctx(comp), arranged.kwargs, _KEY)

        if case.effect_reported:
            assert result.startswith("RESULT-A\n\nAlso: "), result
            assert arranged.expect in result, result
            assert result.endswith(_REPLAY_MARKER), result
        else:
            assert result == "RESULT-A" + _REPLAY_MARKER
        arranged.after()

    @pytest.mark.asyncio
    @pytest.mark.parametrize("tool", TOOLS)
    async def test_without_a_key_the_refusal_stands(self, bm25_only_components, tmp_path, tool):
        comp, mem_dir = bm25_only_components
        await comp.storage.idempotency_claim(tool, _KEY)
        result = await _call(tool, _ctx(comp), {"file": "t.md", "content": _SECRET}, None)
        assert "privacy pattern" in result, result

    @pytest.mark.asyncio
    @pytest.mark.parametrize("tool", TOOLS)
    async def test_writer_contention_leaves_the_refusal(
        self, bm25_only_components, tmp_path, monkeypatch, tool
    ):
        """A writer transaction another task takes after the fast-path miss.

        The namespace-mix refusal, answered under both file locks and holding
        nothing, is answered as it was: the peek says ``unknown`` rather than
        wait or raise.
        """
        comp, mem_dir = bm25_only_components
        await comp.storage.idempotency_claim(tool, _KEY)
        arranged = _namespace_mix(comp, mem_dir, tmp_path, monkeypatch)
        owner = _OwnedWriter(comp)

        async def fast_path_miss(*_a, **_k):
            await owner.start()
            return None

        monkeypatch.setattr(comp.storage, "idempotency_get", fast_path_miss)
        try:
            async with asyncio.timeout(5):
                result = await _call(tool, _ctx(comp), arranged.kwargs, _KEY)
        finally:
            await owner.stop()
        assert arranged.expect in result, result
        assert "in progress" not in result and _REPLAY_MARKER not in result, result
        assert _ledger_rows(comp, tool) == [(_KEY, None)]

    @pytest.mark.asyncio
    @pytest.mark.parametrize("tool", TOOLS)
    async def test_a_failed_ledger_read_reports_the_error_and_the_preflight(
        self, bm25_only_components, tmp_path, monkeypatch, tool
    ):
        """The store's error leads; the preflight's refusal, which reports a hold, follows."""
        comp, mem_dir = bm25_only_components
        arranged = _preflight_stub(comp, mem_dir, tmp_path, monkeypatch)
        monkeypatch.setattr(comp.storage, "idempotency_peek", _unreadable_ledger)
        result = await _call(tool, _ctx(comp), arranged.kwargs, _KEY)
        assert result == "Error: ledger unreadable\n\nAlso: Error: preflight-refused"

    @pytest.mark.asyncio
    async def test_a_failed_ledger_read_raises_from_the_core(
        self, bm25_only_components, tmp_path, monkeypatch
    ):
        """Any other refusal is not answered in place of the store's error."""
        comp, mem_dir = bm25_only_components
        arranged = _size(comp, mem_dir, tmp_path, monkeypatch)
        monkeypatch.setattr(comp.storage, "idempotency_peek", _unreadable_ledger)
        with pytest.raises(StorageError, match="ledger unreadable"):
            await _call("mem_add", _ctx(comp), arranged.kwargs, _KEY)

    @pytest.mark.asyncio
    async def test_a_failed_ledger_read_is_the_batch_tools_error(
        self, bm25_only_components, tmp_path, monkeypatch
    ):
        comp, mem_dir = bm25_only_components
        arranged = _size(comp, mem_dir, tmp_path, monkeypatch)
        monkeypatch.setattr(comp.storage, "idempotency_peek", _unreadable_ledger)
        result = await _call("mem_batch_add", _ctx(comp), arranged.kwargs, _KEY)
        assert result == "Error: ledger unreadable"

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("arrange", "expected"),
        [
            (_size, "Error: restart on the newer release"),
            (
                _preflight_stub,
                "Error: restart on the newer release\n\nAlso: Error: preflight-refused",
            ),
        ],
        ids=["size", "preflight"],
    )
    async def test_a_superseded_schema_shows_its_restart_guidance_through_the_tool(
        self, bm25_only_components, tmp_path, monkeypatch, arrange, expected
    ):
        """The public message, not the diagnostic text, through the decorated ``mem_add``."""
        comp, mem_dir = bm25_only_components
        arranged = arrange(comp, mem_dir, tmp_path, monkeypatch)

        async def superseded(*_a, **_k):
            raise SchemaDowngradeError(
                "diagnostic text naming internals", public_message="restart on the newer release"
            )

        monkeypatch.setattr(comp.storage, "idempotency_peek", superseded)
        result = await mem_add(  # type: ignore[arg-type]
            content="a fresh entry body",
            title="T",
            idempotency_key=_KEY,
            ctx=_ctx(comp),
            **arranged.kwargs,
        )
        assert result == expected


class TestRealPreflightHold:
    @pytest.mark.asyncio
    async def test_a_held_file_reports_its_hold_after_the_ledger_answer(self, bm25_only_components):
        """The preflight's refusal is the only report of the hold it placed."""
        comp, mem_dir = bm25_only_components
        refused = mem_dir / "alpha.md"
        refused.write_text("## A\n\nAlphaword entry about deploys\n", encoding="utf-8")
        stats = await comp.index_engine.index_file(refused, ingress_guarded=True)
        assert stats.indexed_chunks == 1, stats
        with refused.open("a", encoding="utf-8") as fh:
            fh.write("\n## K\n\naws " + "AKIA" + "IOSFODNN7EXAMPLE" + "\n")
        await comp.storage.idempotency_claim("mem_add", _KEY)

        result = await _call("mem_add", _ctx(comp), {"file": "alpha.md"}, _KEY)

        assert result.startswith(_IN_PROGRESS + "\n\nAlso: Error: mem_add refused"), result
        assert "Its indexed chunks are held until the file indexes cleanly." in result, result


# ── Positional guard: every refusal in the window goes through ``refused`` ──


def _own_scope(node: ast.AST):
    """``node``'s descendants, not entering nested functions, lambdas or classes."""
    for child in ast.iter_child_nodes(node):
        yield child
        if not isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda, ast.ClassDef)):
            yield from _own_scope(child)


def _calls_attr(node: ast.AST, attr: str) -> bool:
    return (
        isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr == attr
    )


def _is_refused(value: ast.expr | None) -> bool:
    return (
        isinstance(value, ast.Await)
        and isinstance(value.value, ast.Call)
        and isinstance(value.value.func, ast.Name)
        and value.value.func.id == "refused"
    )


def _mentions(node: ast.AST, name: str) -> bool:
    return any(isinstance(n, ast.Name) and n.id == name for n in ast.walk(node))


def _hands_over(value: ast.expr | None) -> bool:
    """``return await other(..., refused=refused)``: the rest of the call, claim included."""
    call = value.value if isinstance(value, ast.Await) else None
    return isinstance(call, ast.Call) and any(
        k.arg == "refused" and _mentions(k.value, "refused") for k in call.keywords
    )


def _unrouted_refusals(func: ast.AsyncFunctionDef) -> list[int]:
    """Lines of returns between the fast-path lookup and the claim not via ``refused``.

    Between the lookup and the ``refused`` definition only the fast path's own
    replay may return; from that definition to the claim every return goes
    through ``refused``, and so does the retarget loop's ``else``.
    """
    nodes = list(_own_scope(func))
    gets = [n for n in nodes if _calls_attr(n, "idempotency_get")]
    claims = [n for n in nodes if _calls_attr(n, "idempotency_claim")]
    defs = [n for n in nodes if isinstance(n, ast.AsyncFunctionDef) and n.name == "refused"]
    assert len(gets) == 1 and len(claims) == 1 and len(defs) == 1, func.name
    get, opened, claim = gets[0].lineno, defs[0].lineno, claims[0].lineno
    assert get < opened < claim, (func.name, get, opened, claim)
    returns = [n for n in nodes if isinstance(n, ast.Return)]
    replays = [n for n in returns if get < n.lineno < opened]
    assert len(replays) == 1 and _mentions(replays[0], "_REPLAY_MARKER"), func.name
    bad = [
        n.lineno
        for n in returns
        if opened < n.lineno < claim and not (_is_refused(n.value) or _hands_over(n.value))
    ]
    retarget = [
        n
        for n in nodes
        if isinstance(n, ast.For)
        and isinstance(n.iter, ast.Call)
        and _mentions(n.iter, "NS_RETARGET_ATTEMPTS")
    ]
    assert len(retarget) == 1, (func.name, len(retarget))
    for stmt in retarget[0].orelse:
        if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            continue
        for n in [stmt, *_own_scope(stmt)]:
            if isinstance(n, ast.Return) and not _is_refused(n.value):
                bad.append(n.lineno)
    return bad


def _function(source: str, name: str) -> ast.AsyncFunctionDef:
    tree = ast.parse(source)
    found = [n for n in ast.walk(tree) if isinstance(n, ast.AsyncFunctionDef) and n.name == name]
    assert len(found) == 1
    return found[0]


class TestPositionalGuard:
    @pytest.mark.parametrize("name", ["_mem_add_core", "mem_batch_add"])
    def test_every_pre_claim_return_goes_through_refused(self, name):
        source = inspect.getsource(memory_crud)
        assert _unrouted_refusals(_function(source, name)) == []

    def test_the_batch_of_entry_files_routes_its_own_refusals(self):
        """``mem_batch_add`` hands it the rest of the call (ADR-0051)."""
        func = _function(inspect.getsource(memory_crud), "_batch_add_entry_files")
        nodes = list(_own_scope(func))
        (claim,) = [n.lineno for n in nodes if _calls_attr(n, "idempotency_claim")]
        early = [n for n in nodes if isinstance(n, ast.Return) and n.lineno < claim]
        assert early and all(_is_refused(n.value) for n in early)

    _WITNESS = textwrap.dedent(
        """
        async def f(app, key):
            stored = await app.storage.idempotency_get("t", key)
            if stored is not None:
                return stored + _REPLAY_MARKER

            async def refused(message):
                return message  # nested: not this function's return

            if bad_argument:
                return "Error: unrouted"
            if late_replay:
                return stored + _REPLAY_MARKER
            for _attempt in range(NS_RETARGET_ATTEMPTS):
                if bad_target:
                    return await refused("Error: routed")
                state, stored = await app.storage.idempotency_claim("t", key)
                break
            else:

                def helper():
                    return "nested under else: not this function's return"

                return EXHAUSTED
        """
    )

    def test_the_guard_flags_each_unrouted_return_and_nothing_else(self):
        func = _function(self._WITNESS, "f")
        lines = self._WITNESS.splitlines()
        flagged = [lines[n - 1].strip() for n in _unrouted_refusals(func)]
        assert flagged == [
            'return "Error: unrouted"',
            "return stored + _REPLAY_MARKER",
            "return EXHAUSTED",
        ]
