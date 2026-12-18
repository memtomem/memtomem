"""#3268: a write is gated on the tier that owns its directory, not on its spelling.

Two kinds of path used to reach a ``project_shared`` tier without its
confirmation: an alias of the registered directory (another case, another
Unicode form, on a filesystem that treats them as one name), and a shared tier
registered inside a ``project_local`` one, which the classifier reads as local.
The gates now ask which registered tier owns the target by directory identity;
when that differs from the tier the indexer would store, or cannot be proven,
the write is refused.

The tests in the first half import only names that existed before the fix, so
on the unfixed code they fail by behaviour rather than at import.
"""

from __future__ import annotations

import os
import sys
import unicodedata
from datetime import datetime, timezone
from pathlib import Path

import pytest

from memtomem.context._atomic import memory_lock_path
from test_excluded_target_writes import _cli, _patch_cli_components, _web_client

POSIX_ONLY = pytest.mark.skipif(
    sys.platform == "win32",
    reason="ntpath.expanduser guesses ~user as a sibling of the current profile",
)
UNKNOWN_USER_ROOT = Path("~no_such_user_3268/.memtomem/memories")
NFC_NAME = unicodedata.normalize("NFC", "café")
NFD_NAME = unicodedata.normalize("NFD", "café")


def _folds_case(tmp_path: Path) -> bool:
    probe = tmp_path / "case-probe"
    probe.mkdir()
    return (tmp_path / "CASE-PROBE").exists()


def _folds_unicode(tmp_path: Path) -> bool:
    probe = tmp_path / f"nf-probe-{NFC_NAME}"
    probe.mkdir()
    return (tmp_path / f"nf-probe-{NFD_NAME}").exists()


def _need_case_folding(tmp_path: Path) -> None:
    if not _folds_case(tmp_path):
        pytest.skip("this filesystem distinguishes case, so there is no case alias")


def _register(comp, tier: Path, *, create: bool = True) -> Path:
    if create:
        tier.mkdir(parents=True)
    comp.config.indexing.project_memory_dirs = [*comp.config.indexing.project_memory_dirs, tier]
    return tier


def _raised(exc_info) -> str:
    return type(exc_info.value).__name__


# ---------------------------------------------------------------------------
# resolve_target_scope, through its public name
# ---------------------------------------------------------------------------


def _resolve(target: Path, memory_dirs, project_memory_dirs):
    from memtomem.integrations.langgraph import resolve_target_scope

    return resolve_target_scope(target, list(memory_dirs), list(project_memory_dirs))


def _assert_alias_is_gated_as_shared(alias: Path, canonical: Path, memory_dirs, pmdirs) -> None:
    """An alias of a shared tier is gated as shared or refused; never passed as user.

    Where ``resolve()`` keeps the alias spelling (macOS), the gate and the
    indexer would disagree, so the write is refused. Where it returns the
    spelling on disk (Windows reads it back from the filesystem), both read the
    canonical path, and the answer is the shared tier itself.
    """
    if alias.resolve().parts == canonical.resolve().parts:
        assert _resolve(alias, memory_dirs, pmdirs) == "project_shared"
        return
    with pytest.raises(Exception) as exc_info:
        _resolve(alias, memory_dirs, pmdirs)
    assert _raised(exc_info) == "TierWouldNotRoundTrip"


def test_a_shared_tier_nested_in_a_local_tier_keeps_its_own_tier(tmp_path):
    mem = tmp_path / "mem"
    local = mem / "proj" / ".memtomem" / "memories.local"
    shared = local / "child" / ".memtomem" / "memories"
    shared.mkdir(parents=True)

    assert _resolve(shared / "notes.md", [mem], [local, shared]) == "project_shared"
    assert _resolve(local / "notes.md", [mem], [local, shared]) == "project_local"


def test_a_local_tier_nested_in_a_shared_tier_keeps_its_own_tier(tmp_path):
    mem = tmp_path / "mem"
    shared = mem / "proj" / ".memtomem" / "memories"
    local = shared / "child" / ".memtomem" / "memories.local"
    local.mkdir(parents=True)

    assert _resolve(local / "notes.md", [mem], [shared, local]) == "project_local"
    assert _resolve(shared / "notes.md", [mem], [shared, local]) == "project_shared"


def test_a_case_alias_of_a_registered_tier_is_refused(tmp_path):
    _need_case_folding(tmp_path)
    mem = tmp_path / "mem"
    shared = mem / "proj" / ".memtomem" / "memories"
    shared.mkdir(parents=True)
    alias = mem / "proj" / ".MEMTOMEM" / "MEMORIES" / "notes.md"

    _assert_alias_is_gated_as_shared(alias, shared / "notes.md", [mem], [shared])


def test_a_unicode_alias_of_a_registered_tier_is_refused(tmp_path):
    if not _folds_unicode(tmp_path):
        pytest.skip("this filesystem distinguishes Unicode normal forms")
    mem = tmp_path / "mem"
    shared = mem / NFC_NAME / ".memtomem" / "memories"
    shared.mkdir(parents=True)
    alias = mem / NFD_NAME / ".memtomem" / "memories" / "notes.md"

    _assert_alias_is_gated_as_shared(alias, shared / "notes.md", [mem], [shared])


def test_an_alias_of_a_tier_not_created_yet_is_refused(tmp_path):
    """The write itself would create the registered tier under another spelling.

    Neither spelling exists, so identity cannot be proven either way; on a
    case-insensitive filesystem the write would land in the tier. Refused on
    every platform.
    """
    mem = tmp_path / "mem"
    (mem / "proj").mkdir(parents=True)
    shared = mem / "proj" / ".memtomem" / "memories"

    with pytest.raises(Exception) as exc_info:
        _resolve(mem / "proj" / ".MEMTOMEM" / "MEMORIES" / "notes.md", [mem], [shared])

    assert _raised(exc_info) == "TargetTierUnknown"
    assert str(mem) not in str(exc_info.value)


def test_an_unprovable_deeper_candidate_does_not_weaken_a_shared_ancestor(tmp_path):
    """A missing local tier spelled like the target must not decide it.

    ``S`` is a registered shared tier; ``S/Child/.memtomem/memories.local`` is
    registered but absent. Read as the owner, the absent local tier would
    downgrade ``S/child/...`` to ``project_local``, and the indexer agrees, so
    the write would pass without the shared confirmation.
    """
    mem = tmp_path / "mem"
    shared = mem / "proj" / ".memtomem" / "memories"
    shared.mkdir(parents=True)
    absent_local = shared / "Child" / ".memtomem" / "memories.local"

    with pytest.raises(Exception) as exc_info:
        _resolve(
            shared / "child" / ".memtomem" / "memories.local" / "x.md",
            [mem],
            [shared, absent_local],
        )

    assert _raised(exc_info) == "TargetTierUnknown"


def test_a_registration_spelled_as_an_alias_is_refused(tmp_path):
    """The registry, not the target, carries the other spelling.

    ``proj/.MEMTOMEM/MEMORIES`` has no literal tier pair, so it names no tier by
    spelling; a target under it used to pass as ``user``.
    """
    mem = tmp_path / "mem"
    registered = mem / "proj" / ".MEMTOMEM" / "MEMORIES"
    registered.mkdir(parents=True)

    with pytest.raises(Exception) as exc_info:
        _resolve(registered / "notes.md", [mem], [registered])

    assert _raised(exc_info) == "TargetTierUnknown"


@POSIX_ONLY
def test_an_unexpandable_registered_root_is_refused_with_the_helpers_own_error(tmp_path):
    mem = tmp_path / "mem"
    mem.mkdir()

    with pytest.raises(Exception) as exc_info:
        _resolve(mem / "notes.md", [mem], [UNKNOWN_USER_ROOT])

    assert _raised(exc_info) == "TargetTierUnknown"
    assert "no_such_user" not in str(exc_info.value)


def test_a_plain_user_target_is_still_user(tmp_path):
    mem = tmp_path / "mem"
    shared = mem / "proj" / ".memtomem" / "memories"
    shared.mkdir(parents=True)
    (mem / "notes").mkdir()

    assert _resolve(mem / "notes" / "x.md", [mem], [shared]) == "user"
    assert _resolve(shared / "x.md", [mem], [shared]) == "project_shared"


# ---------------------------------------------------------------------------
# resolve_scope_target: a derived target that a link carries elsewhere
# ---------------------------------------------------------------------------


def _symlink_or_skip(link: Path, target: Path) -> None:
    try:
        link.symlink_to(target)
    except (OSError, NotImplementedError) as exc:
        pytest.skip(f"symlinks unavailable: {exc}")


def _scope_target(base: Path, name: str, scope, pmdirs):
    from memtomem.memory_scope import resolve_scope_target

    return resolve_scope_target(base, name, scope=scope, project_memory_dirs=list(pmdirs))


def test_a_local_day_file_linked_into_a_nested_shared_tier_is_refused(tmp_path):
    from memtomem.memory_scope import MemoryScopeError

    local = tmp_path / "proj" / ".memtomem" / "memories.local"
    shared = local / "child" / ".memtomem" / "memories"
    shared.mkdir(parents=True)
    _symlink_or_skip(local / "day.md", shared / "day.md")

    with pytest.raises(MemoryScopeError, match="not in the project_local memory directory"):
        _scope_target(local, "day.md", "project_local", [local, shared])


def test_a_user_day_file_linked_to_an_alias_of_an_absent_tier_is_refused(tmp_path):
    from memtomem.memory_scope import MemoryScopeError

    mem = tmp_path / "mem"
    (mem / "proj").mkdir(parents=True)
    shared = mem / "proj" / ".memtomem" / "memories"
    _symlink_or_skip(mem / "day.md", mem / "proj" / ".MEMTOMEM" / "MEMORIES" / "day.md")

    with pytest.raises(MemoryScopeError):
        _scope_target(mem, "day.md", "user", [shared])


def test_a_user_day_file_linked_to_a_case_alias_of_a_tier_is_refused(tmp_path):
    from memtomem.memory_scope import MemoryScopeError

    _need_case_folding(tmp_path)
    mem = tmp_path / "mem"
    shared = mem / "proj" / ".memtomem" / "memories"
    shared.mkdir(parents=True)
    _symlink_or_skip(mem / "day.md", mem / "proj" / ".MEMTOMEM" / "MEMORIES" / "day.md")

    with pytest.raises(MemoryScopeError):
        _scope_target(mem, "day.md", "user", [shared])


def test_an_unlinked_user_day_file_does_not_read_the_registry(tmp_path):
    """No link was followed, so a broken registration elsewhere does not matter."""
    mem = tmp_path / "mem"
    mem.mkdir()

    target = _scope_target(mem, "day.md", "user", [UNKNOWN_USER_ROOT])

    assert target == (mem / "day.md").resolve()


# ---------------------------------------------------------------------------
# Write surfaces
# ---------------------------------------------------------------------------

ABSENT_ALIAS = "proj/.MEMTOMEM/MEMORIES/notes.md"


def _neither_spelling_exists(mem: Path) -> None:
    for spelled in (
        mem / "proj" / ".memtomem" / "memories" / "notes.md",
        mem / "proj" / ".MEMTOMEM" / "MEMORIES" / "notes.md",
    ):
        assert not spelled.exists(), spelled
        assert not memory_lock_path(spelled).exists(), spelled


async def _mm_add_file(comp, monkeypatch, file: str):
    from test_explicit_file_tier_gate import _mm_add

    _patch_cli_components(monkeypatch, comp)
    return await _cli(_mm_add(file, scope="user", confirm=False))


async def _web_add_file(comp, file: str):
    async with _web_client(comp) as client:
        resp = await client.post(
            "/api/add",
            json={"content": "NEW ENTRY", "file": file, "scope": "user"},
        )
    return None if resp.status_code == 200 else resp.json()["detail"]


@pytest.mark.asyncio
@pytest.mark.parametrize("surface", ["cli", "web"])
async def test_cli_and_web_refuse_an_alias_of_an_absent_tier(
    bm25_only_components, monkeypatch, surface
):
    comp, mem = bm25_only_components
    (mem / "proj").mkdir()
    _register(comp, mem / "proj" / ".memtomem" / "memories", create=False)

    if surface == "cli":
        result = await _mm_add_file(comp, monkeypatch, ABSENT_ALIAS)
    else:
        result = await _web_add_file(comp, ABSENT_ALIAS)

    assert result is not None and "Could not tell which memory tier" in result, result
    _neither_spelling_exists(mem)


@pytest.mark.asyncio
@pytest.mark.parametrize("surface", ["cli", "web"])
async def test_cli_and_web_refuse_a_case_alias(bm25_only_components, monkeypatch, surface):
    comp, mem = bm25_only_components
    _need_case_folding(mem)
    shared = _register(comp, mem / "proj" / ".memtomem" / "memories")

    if surface == "cli":
        result = await _mm_add_file(comp, monkeypatch, ABSENT_ALIAS)
    else:
        result = await _web_add_file(comp, ABSENT_ALIAS)

    assert result is not None and "nothing was written" in result.lower(), result
    assert not (shared / "notes.md").exists()


@pytest.mark.asyncio
async def test_cli_still_writes_a_plain_user_file(bm25_only_components, monkeypatch):
    """Positive control for the two refusals above."""
    comp, mem = bm25_only_components
    (mem / "proj").mkdir()
    _register(comp, mem / "proj" / ".memtomem" / "memories", create=False)

    result = await _mm_add_file(comp, monkeypatch, "notes/x.md")

    assert result is None, result
    assert "NEW ENTRY" in (mem / "notes" / "x.md").read_text(encoding="utf-8")


async def _promote(comp, file: Path):
    await comp.storage.scratch_set("k", "plain note")
    async with _web_client(comp) as client:
        return await client.post("/api/scratch/k/promote", json={"file": str(file)})


@pytest.mark.asyncio
async def test_scratch_promote_refuses_an_alias_of_an_absent_tier(bm25_only_components):
    comp, mem = bm25_only_components
    (mem / "proj").mkdir()
    _register(comp, mem / "proj" / ".memtomem" / "memories", create=False)

    resp = await _promote(comp, mem / ABSENT_ALIAS)

    assert resp.status_code == 422, resp.text
    _neither_spelling_exists(mem)
    assert not (await comp.storage.scratch_get("k"))["promoted"]


@pytest.mark.asyncio
async def test_scratch_promote_still_writes_a_plain_user_file(bm25_only_components):
    comp, mem = bm25_only_components
    (mem / "proj").mkdir()
    _register(comp, mem / "proj" / ".memtomem" / "memories", create=False)

    resp = await _promote(comp, mem / "notes.md")

    assert resp.status_code == 200, resp.text
    assert "plain note" in (mem / "notes.md").read_text(encoding="utf-8")


def _assert_states_the_mismatch_only(result: str) -> None:
    """The MCP refusal names the disagreement and claims no cause it has not proven.

    An earlier wording chose between "respell it" and "refused however it is
    spelled", and review found cases that each choice got wrong.
    """
    from memtomem.server.tools import memory_crud

    assert result == memory_crud._TIER_MISMATCH_ERROR, result
    assert result == (
        "Error: file= lies in a memory tier other than the one its path would be indexed as, "
        "so the gates and later edits would disagree about it; nothing was written. A path "
        "spelled in another case or Unicode form than its tier's registration, or a tier "
        "registered inside another tier, can cause this."
    )


def _mcp_ctx(comp):
    from helpers import StubCtx
    from memtomem.server.context import AppContext

    return StubCtx(AppContext.from_components(comp))


@pytest.mark.asyncio
async def test_mcp_mem_add_refuses_an_alias_of_an_absent_tier(bm25_only_components):
    from memtomem.server.tools import memory_crud

    comp, mem = bm25_only_components
    (mem / "proj").mkdir()
    _register(comp, mem / "proj" / ".memtomem" / "memories", create=False)

    result = await memory_crud.mem_add(
        "NEW ENTRY", file=ABSENT_ALIAS, idempotency_key="k1", ctx=_mcp_ctx(comp)
    )

    assert result.startswith("Error:"), result
    assert str(mem) not in result
    _neither_spelling_exists(mem)


@pytest.mark.asyncio
async def test_mcp_mem_add_gates_a_file_in_a_shared_tier_nested_in_a_local_one(
    bm25_only_components,
):
    from memtomem.server.tools import memory_crud

    comp, mem = bm25_only_components
    local = _register(comp, mem / "proj" / ".memtomem" / "memories.local")
    shared = _register(comp, local / "child" / ".memtomem" / "memories")
    file = "proj/.memtomem/memories.local/child/.memtomem/memories/notes.md"

    unconfirmed = await memory_crud.mem_add(
        "NEW ENTRY", file=file, idempotency_key="k1", ctx=_mcp_ctx(comp)
    )
    assert "confirm_project_shared=True" in unconfirmed, unconfirmed

    wrong_scope = await memory_crud.mem_add(
        "NEW ENTRY", file=file, idempotency_key="k2", scope="project_local", ctx=_mcp_ctx(comp)
    )
    assert wrong_scope.startswith("Error:"), wrong_scope
    assert not (shared / "notes.md").exists()

    confirmed = await memory_crud.mem_add(
        "NEW ENTRY",
        file=file,
        idempotency_key="k3",
        confirm_project_shared=True,
        ctx=_mcp_ctx(comp),
    )
    assert not confirmed.startswith("Error"), confirmed
    chunks = await comp.storage.list_chunks_by_source(shared / "notes.md")
    assert chunks and all(c.metadata.scope == "project_shared" for c in chunks)


@pytest.mark.asyncio
async def test_mcp_mem_add_refuses_a_case_alias_by_the_mismatch(bm25_only_components):
    from memtomem.server.tools import memory_crud

    comp, mem = bm25_only_components
    _need_case_folding(mem)
    shared = _register(comp, mem / "proj" / ".memtomem" / "memories")
    alias = mem / ABSENT_ALIAS

    result = await memory_crud.mem_add(
        "NEW ENTRY", file=ABSENT_ALIAS, idempotency_key="a1", ctx=_mcp_ctx(comp)
    )

    assert result.startswith("Error:"), result
    assert not (shared / "notes.md").exists()
    if alias.resolve().parts != (shared / "notes.md").resolve().parts:
        # Where ``resolve()`` reads the on-disk spelling back (Windows), the
        # resolved-spelling check refuses first, with its own message.
        _assert_states_the_mismatch_only(result)


@pytest.mark.asyncio
async def test_mcp_mem_add_refuses_an_alias_of_a_nested_local_tier_by_the_mismatch(
    bm25_only_components,
):
    """Read as the outer shared tier by its spelling, while a local tier holds it."""
    from memtomem.server.tools import memory_crud

    comp, mem = bm25_only_components
    _need_case_folding(mem)
    shared = _register(comp, mem / "proj" / ".memtomem" / "memories")
    local = _register(comp, shared / "child" / ".memtomem" / "memories.local")
    file = "proj/.memtomem/memories/child/.MEMTOMEM/MEMORIES.LOCAL/notes.md"
    alias = mem / file

    result = await memory_crud.mem_add(
        "NEW ENTRY", file=file, idempotency_key="n1", ctx=_mcp_ctx(comp)
    )

    assert result.startswith("Error:"), result
    assert not (local / "notes.md").exists()
    if alias.resolve().parts != (local / "notes.md").resolve().parts:
        _assert_states_the_mismatch_only(result)


@pytest.mark.asyncio
async def test_mcp_mem_add_asks_for_the_tier_directory_when_a_project_dir_is_registered(
    bm25_only_components,
):
    """A registered directory with no tier marker owns no tier: register the tier itself."""
    from memtomem.server.tools import memory_crud

    comp, mem = bm25_only_components
    proj = mem.parent / "proj"
    _register(comp, proj)
    target = proj / ".memtomem" / "memories" / "notes.md"

    result = await memory_crud.mem_add(
        "NEW ENTRY", file=str(target), idempotency_key="u1", ctx=_mcp_ctx(comp)
    )

    assert result.startswith("Error:"), result
    assert result == (
        "Error: file= is shaped as a project memory tier, but no registered tier directory "
        "owns it, so its tier is unknown; nothing was written. indexing.project_memory_dirs "
        "takes a tier's own <project>/.memtomem/memories or memories.local directory, or a "
        "subdirectory of it that contains file=; a project directory listed there is not a tier."
    ), result
    assert not target.exists()


@pytest.mark.asyncio
async def test_mcp_mem_add_writes_into_a_registered_subdirectory_of_a_tier(
    bm25_only_components,
):
    """What the unregistered refusal offers: a registered subdirectory of a tier owns
    the files under it, without registering the whole tier."""
    from memtomem.server.tools import memory_crud

    comp, mem = bm25_only_components
    team = _register(comp, mem / "proj" / ".memtomem" / "memories" / "team")

    result = await memory_crud.mem_add(
        "NEW ENTRY",
        file=str(team / "notes.md"),
        confirm_project_shared=True,
        idempotency_key="sub",
        ctx=_mcp_ctx(comp),
    )

    assert not result.startswith("Error"), result
    assert "NEW ENTRY" in (team / "notes.md").read_text(encoding="utf-8")


@pytest.mark.asyncio
async def test_mcp_mem_batch_add_refuses_an_alias_of_an_absent_tier(bm25_only_components):
    from memtomem.server.tools import memory_crud

    comp, mem = bm25_only_components
    (mem / "proj").mkdir()
    _register(comp, mem / "proj" / ".memtomem" / "memories", create=False)

    result = await memory_crud.mem_batch_add(
        [{"key": "a", "value": "NEW ENTRY"}],
        file=ABSENT_ALIAS,
        idempotency_key="b1",
        ctx=_mcp_ctx(comp),
    )

    assert result.startswith("Error:"), result
    _neither_spelling_exists(mem)


@pytest.mark.asyncio
async def test_mcp_mem_add_still_writes_a_registered_shared_tier_with_consent(
    bm25_only_components,
):
    """Positive control: the canonical spelling of a non-nested shared tier."""
    from memtomem.server.tools import memory_crud

    comp, mem = bm25_only_components
    shared = _register(comp, mem / "proj" / ".memtomem" / "memories")

    result = await memory_crud.mem_add(
        "NEW ENTRY",
        file="proj/.memtomem/memories/notes.md",
        confirm_project_shared=True,
        idempotency_key="ok",
        ctx=_mcp_ctx(comp),
    )

    assert not result.startswith("Error"), result
    assert "NEW ENTRY" in (shared / "notes.md").read_text(encoding="utf-8")


TIER_TEXT = "# Shared\n\nA note in the git-tracked tier.\n"


@pytest.mark.asyncio
@pytest.mark.parametrize("tool", ["mem_add", "mem_batch_add"])
async def test_mcp_local_day_file_linked_into_a_nested_shared_tier_is_refused(
    bm25_only_components, monkeypatch, tool
):
    """The MCP writers pass the project scope to the day file's target check."""
    from unittest.mock import AsyncMock

    import memtomem.runtime.project_context as project_context
    from memtomem.memory_scope import day_file_name
    from memtomem.server.tools import memory_crud
    from memtomem.server.tools import search as search_tools

    comp, mem = bm25_only_components
    proj = mem.parent / "proj"
    local = _register(comp, proj / ".memtomem" / "memories.local")
    shared = _register(comp, local / "child" / ".memtomem" / "memories")
    note = shared / "notes.md"
    note.write_text(TIER_TEXT, encoding="utf-8")
    monkeypatch.setattr(search_tools, "_resolve_project_context_root", lambda comp: proj)
    monkeypatch.setattr(project_context, "_resolve_project_context_root", lambda comp: proj)
    today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    _symlink_or_skip(
        local / day_file_name(None, comp.config.namespace.default_namespace, date_str=today),
        note,
    )
    index = AsyncMock(wraps=comp.index_engine.index_file)
    monkeypatch.setattr(comp.index_engine, "index_file", index)

    if tool == "mem_add":
        result = await memory_crud.mem_add(
            "NEW ENTRY", scope="project_local", idempotency_key="d1", ctx=_mcp_ctx(comp)
        )
    else:
        result = await memory_crud.mem_batch_add(
            [{"key": "a", "value": "NEW ENTRY"}],
            scope="project_local",
            idempotency_key="d2",
            ctx=_mcp_ctx(comp),
        )

    assert result.startswith("Error: ") and "nothing was written" in result, result
    assert note.read_text(encoding="utf-8") == TIER_TEXT
    index.assert_not_awaited()


# LangGraph MemtomemStore -----------------------------------------------------


def _lg_store(tmp_path: Path, mem: Path, pmdirs):
    from memtomem.integrations.langgraph import MemtomemStore

    return MemtomemStore(
        config_overrides={
            "storage": {"sqlite_path": tmp_path / "lg.db"},
            "indexing": {"memory_dirs": [mem], "project_memory_dirs": list(pmdirs)},
            "embedding": {"dimension": 1024},
            "search": {"enable_dense": False},
        }
    )


@pytest.mark.asyncio
async def test_langgraph_store_refuses_an_alias_of_an_absent_tier(tmp_path, monkeypatch):
    from helpers import isolate_memtomem_env

    isolate_memtomem_env(monkeypatch)
    mem = tmp_path / "mem"
    (mem / "proj").mkdir(parents=True)
    store = _lg_store(tmp_path, mem, [mem / "proj" / ".memtomem" / "memories"])
    try:
        refused = await store.add("NEW ENTRY", file=str(mem / ABSENT_ALIAS))
        written = await store.add("NEW ENTRY", file=str(mem / "notes.md"))
    finally:
        await store.close()

    assert isinstance(refused, dict) and refused.get("error") == "target_tier_unknown", refused
    _neither_spelling_exists(mem)
    assert "error" not in written, written


@POSIX_ONLY
@pytest.mark.asyncio
async def test_langgraph_store_answers_an_unexpandable_file_with_an_error(tmp_path, monkeypatch):
    from helpers import isolate_memtomem_env

    isolate_memtomem_env(monkeypatch)
    mem = tmp_path / "mem"
    mem.mkdir()
    store = _lg_store(tmp_path, mem, [])
    try:
        refused = await store.add("NEW ENTRY", file="~no_such_user_3268/x.md")
    finally:
        await store.close()

    assert isinstance(refused, dict) and refused.get("error") == "target_tier_unknown", refused


# LangGraph BaseStore and HybridStore -----------------------------------------


def _register_env(monkeypatch, *tiers: Path) -> None:
    """Registered the way ``test_langgraph_basestore`` does: these stores load their own config."""
    listed = ", ".join(f'"{t.as_posix()}"' for t in tiers)
    monkeypatch.setenv("MEMTOMEM_INDEXING__PROJECT_MEMORY_DIRS", f"[{listed}]")


def test_basestore_refuses_a_root_under_an_alias_of_an_absent_tier(tmp_path, monkeypatch):
    pytest.importorskip("langgraph")
    from memtomem.integrations.langgraph_store import MemtomemBaseStore

    (tmp_path / "proj").mkdir()
    _register_env(monkeypatch, tmp_path / "proj" / ".memtomem" / "memories")
    root = tmp_path / "proj" / ".MEMTOMEM" / "MEMORIES" / "store"

    with pytest.raises(Exception) as exc_info:
        MemtomemBaseStore(root=root, scope="user")

    assert _raised(exc_info) == "TargetTierUnknown"
    assert not root.exists()
    assert not (tmp_path / "proj" / ".memtomem" / "memories").exists()


def test_basestore_escalates_a_root_under_a_case_alias(tmp_path, monkeypatch):
    pytest.importorskip("langgraph")
    from memtomem.integrations.langgraph_store import MemtomemBaseStore

    _need_case_folding(tmp_path)
    shared = tmp_path / "proj" / ".memtomem" / "memories"
    shared.mkdir(parents=True)
    _register_env(monkeypatch, shared)
    root = tmp_path / "proj" / ".MEMTOMEM" / "MEMORIES" / "store"

    with pytest.raises(ValueError, match="confirm_project_shared"):
        MemtomemBaseStore(root=root, scope="user")
    assert not root.exists()
    store = MemtomemBaseStore(root=root, scope="user", confirm_project_shared=True)
    assert store.scope == "project_shared"
    store.put(("users",), "k", {"text": "apples"})
    assert [p for p in (shared / "store").rglob("*") if p.is_file()], "the consented put landed"


def test_basestore_escalates_a_root_in_a_shared_tier_nested_in_a_local_one(tmp_path, monkeypatch):
    pytest.importorskip("langgraph")
    from memtomem.integrations.langgraph_store import MemtomemBaseStore

    local = tmp_path / "proj" / ".memtomem" / "memories.local"
    shared = local / "child" / ".memtomem" / "memories"
    shared.mkdir(parents=True)
    _register_env(monkeypatch, local, shared)

    with pytest.raises(ValueError, match="confirm_project_shared"):
        MemtomemBaseStore(root=shared / "store", scope="user")
    assert not (shared / "store").exists()
    store = MemtomemBaseStore(root=shared / "store", scope="user", confirm_project_shared=True)
    assert store.scope == "project_shared"
    store.put(("users",), "k", {"text": "apples"})
    assert [p for p in (shared / "store").rglob("*") if p.is_file()], "the consented put landed"


def test_hybridstore_escalates_a_path_in_a_shared_tier_nested_in_a_local_one(tmp_path, monkeypatch):
    pytest.importorskip("langgraph")
    from memtomem.integrations.langgraph_hybrid_store import MemtomemHybridStore

    local = tmp_path / "proj" / ".memtomem" / "memories.local"
    shared = local / "child" / ".memtomem" / "memories"
    shared.mkdir(parents=True)
    _register_env(monkeypatch, local, shared)
    path = shared / "hybrid.db"

    with pytest.raises(ValueError, match="confirm_project_shared"):
        MemtomemHybridStore(path, scope="project_local")
    assert not path.exists()

    store = MemtomemHybridStore(path, scope="project_local", confirm_project_shared=True)
    assert store.scope == "project_shared"


@POSIX_ONLY
def test_hybridstore_refuses_an_unexpandable_path_without_naming_it(monkeypatch):
    pytest.importorskip("langgraph")
    from memtomem.integrations.langgraph_hybrid_store import MemtomemHybridStore

    _register_env(monkeypatch)

    with pytest.raises(Exception) as exc_info:
        MemtomemHybridStore(UNKNOWN_USER_ROOT / "hybrid.db")

    assert _raised(exc_info) == "TargetTierUnknown"
    assert "no_such_user" not in str(exc_info.value)


# ---------------------------------------------------------------------------
# project_tier_owning: deterministic cases on every platform
# ---------------------------------------------------------------------------


def _owning(path: Path, pmdirs):
    from memtomem.memory_scope import project_tier_owning

    return project_tier_owning(path, list(pmdirs))


def test_owning_takes_a_roots_tier_from_its_innermost_marker(tmp_path):
    local = tmp_path / "p" / ".memtomem" / "memories.local"
    shared = local / "c" / ".memtomem" / "memories"
    team = tmp_path / "q" / ".memtomem" / "memories" / "team"
    for d in (shared, team):
        d.mkdir(parents=True)

    assert _owning(shared / "x.md", [local, shared]) == "project_shared"
    assert _owning(local / "x.md", [local, shared]) == "project_local"
    assert _owning(team / "x.md", [team]) == "project_shared"
    assert _owning(tmp_path / "elsewhere.md", [local, shared, team]) is None


def test_owning_ignores_a_root_with_no_tier_marker(tmp_path):
    registered = tmp_path / "base" / "registered"
    registered.mkdir(parents=True)

    assert _owning(registered / "x.md", [registered]) is None


def test_same_directory_reads_one_existing_side_as_two_names(tmp_path):
    from memtomem.memory_scope import _same_directory

    (tmp_path / "a").mkdir()

    assert _same_directory(tmp_path / "a", tmp_path / "b") is False
    assert _same_directory(tmp_path / "b", tmp_path / "a") is False
    assert _same_directory(tmp_path / "b", tmp_path / "c") is None


def test_owning_treats_one_existing_side_as_a_different_directory(tmp_path):
    """Where one spelling of the tier exists and the other does not, they are two names."""
    if _folds_case(tmp_path):
        pytest.skip("on a case-insensitive filesystem both spellings exist")
    shared = tmp_path / "proj" / ".memtomem" / "memories"
    other = tmp_path / "proj" / ".MEMTOMEM" / "MEMORIES"
    other.mkdir(parents=True)

    assert _owning(other / "x.md", [shared]) is None


def test_owning_proves_an_alias_by_identity(tmp_path, monkeypatch):
    """The identity branch, exercised where the filesystem has no case alias."""
    from memtomem import memory_scope

    shared = tmp_path / "proj" / ".memtomem" / "memories"
    alias = tmp_path / "proj" / ".MEMTOMEM" / "MEMORIES"
    for d in (shared, alias):
        d.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(memory_scope, "_same_directory", lambda a, b: True)

    assert _owning(alias / "x.md", [shared]) == "project_shared"


def test_owning_refuses_an_unprovable_identity(tmp_path, monkeypatch):
    from memtomem import memory_scope

    shared = tmp_path / "proj" / ".memtomem" / "memories"
    alias = tmp_path / "proj" / ".MEMTOMEM" / "MEMORIES"
    for d in (shared, alias):
        d.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(memory_scope, "_same_directory", lambda a, b: None)

    with pytest.raises(memory_scope.TargetTierUnknown):
        _owning(alias / "x.md", [shared])


def test_same_directory_reports_no_inode_as_unprovable(tmp_path, monkeypatch):
    from memtomem import memory_scope

    a = tmp_path / "a"
    a.mkdir()
    real_stat = os.stat

    class _NoInode:
        def __init__(self, st):
            self.st_dev, self.st_ino, self.st_mode = st.st_dev, 0, st.st_mode

    monkeypatch.setattr(memory_scope.os, "stat", lambda p, *a_, **k: _NoInode(real_stat(p)))

    assert memory_scope._same_directory(a, a) is None


def test_same_directory_reports_a_failed_stat_as_unprovable(tmp_path, monkeypatch):
    from memtomem import memory_scope

    a = tmp_path / "a"
    a.mkdir()

    def _denied(p, *args, **kwargs):
        raise PermissionError(13, "denied")

    monkeypatch.setattr(memory_scope.os, "stat", _denied)

    assert memory_scope._same_directory(a, a) is None


def test_owning_does_not_stat_an_unrelated_root(tmp_path, monkeypatch):
    """Only a root whose folded spelling matches is asked about its identity."""
    from memtomem import memory_scope

    other = tmp_path / "other" / ".memtomem" / "memories"
    mem = tmp_path / "mem"
    mem.mkdir()
    called: list = []
    monkeypatch.setattr(memory_scope, "_same_directory", lambda a, b: called.append(b))

    assert _owning(mem / "x.md", [other]) is None
    assert called == []


@pytest.mark.parametrize("reverse", [False, True], ids=["in-order", "reversed"])
def test_owning_refuses_two_tiers_proven_at_one_directory(tmp_path, monkeypatch, reverse):
    """Both orders: a registry that lists them the other way must not change the answer."""
    from memtomem import memory_scope

    # Neither directory is created: ``_same_directory`` is replaced below, and
    # on Windows ``resolve()`` would read an existing ``MEMORIES`` back as
    # ``memories``, leaving one registration rather than two.
    shared = tmp_path / "proj" / ".memtomem" / "memories"
    registered_alias = tmp_path / "proj" / ".memtomem" / "MEMORIES"
    monkeypatch.setattr(
        memory_scope,
        "_registered_root_tier",
        lambda r: "project_shared" if r.name == "memories" else "project_local",
    )
    monkeypatch.setattr(memory_scope, "_same_directory", lambda a, b: True)

    registry = [shared, registered_alias]
    with pytest.raises(memory_scope.TargetTierUnknown):
        _owning(shared / "x.md", registry[::-1] if reverse else registry)


def test_target_tier_unknown_is_public_on_the_langgraph_module():
    from memtomem import memory_scope
    from memtomem.integrations import langgraph as lg

    assert lg.TargetTierUnknown is memory_scope.TargetTierUnknown
    assert "TargetTierUnknown" in lg.__all__


def test_a_folded_inner_marker_does_not_fall_back_to_the_outer_local_one(tmp_path):
    """``child/.MEMTOMEM/MEMORIES`` inside a local tier must not be read as that local tier."""
    from memtomem.memory_scope import TargetTierUnknown, _registered_root_tier

    root = tmp_path / "p" / ".memtomem" / "memories.local" / "child" / ".MEMTOMEM" / "MEMORIES"
    root.mkdir(parents=True)

    with pytest.raises(TargetTierUnknown):
        _registered_root_tier(root)
    with pytest.raises(TargetTierUnknown):
        _owning(root / "x.md", [root])


def test_a_marker_with_no_project_above_it_names_no_tier():
    from memtomem.memory_scope import _registered_root_tier

    anchor = Path(Path.cwd().anchor)
    assert _registered_root_tier(anchor / ".memtomem" / "memories") is None
    assert _registered_root_tier(anchor / ".MEMTOMEM" / "MEMORIES") is None


@POSIX_ONLY
def test_a_project_day_file_with_an_unexpandable_sibling_registration_is_refused_without_a_path(
    tmp_path,
):
    from memtomem.memory_scope import MemoryScopeError

    local = tmp_path / "proj" / ".memtomem" / "memories.local"
    local.mkdir(parents=True)

    with pytest.raises(MemoryScopeError) as exc_info:
        _scope_target(local, "day.md", "project_local", [local, UNKNOWN_USER_ROOT])

    assert "no_such_user" not in str(exc_info.value)


# ---------------------------------------------------------------------------
# #3981: memory_dirs[0] itself spelled as an alias of a registered tier
# ---------------------------------------------------------------------------


def _alias_base_of_an_absent_tier(mem: Path) -> tuple[Path, Path]:
    """A registered shared tier and an alias of it as the user base; neither exists."""
    (mem / "proj").mkdir(parents=True, exist_ok=True)
    return mem / "proj" / ".memtomem" / "memories", mem / "proj" / ".MEMTOMEM" / "MEMORIES"


@pytest.mark.asyncio
async def test_mcp_day_file_refuses_a_user_base_that_aliases_a_tier(bm25_only_components):
    from memtomem.server.tools import memory_crud

    comp, mem = bm25_only_components
    registered, alias = _alias_base_of_an_absent_tier(mem)
    _register(comp, registered, create=False)
    comp.config.indexing.memory_dirs = [alias]

    result = await memory_crud.mem_add("NEW ENTRY", idempotency_key="k3981", ctx=_mcp_ctx(comp))

    assert result.startswith("Error:"), result
    assert "indexing.memory_dirs[0]" in result
    assert not registered.exists() and not alias.exists()


def test_basestore_without_a_root_refuses_a_user_base_that_aliases_a_tier(tmp_path, monkeypatch):
    pytest.importorskip("langgraph")
    import json

    import memtomem.config as cfg
    from helpers import isolate_memtomem_env
    from memtomem.errors import ConfigError
    from memtomem.integrations.langgraph_store import MemtomemBaseStore

    isolate_memtomem_env(monkeypatch)
    monkeypatch.setattr(cfg, "load_config_overrides", lambda *a, **k: None)
    registered, alias = _alias_base_of_an_absent_tier(tmp_path)
    monkeypatch.setenv("MEMTOMEM_INDEXING__MEMORY_DIRS", json.dumps([alias.as_posix()]))
    _register_env(monkeypatch, registered)

    with pytest.raises(ConfigError, match=r"indexing\.memory_dirs\[0\]"):
        MemtomemBaseStore(scope="user")

    assert not registered.exists() and not alias.exists()
