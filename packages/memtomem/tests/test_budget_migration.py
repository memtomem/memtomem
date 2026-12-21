import hashlib
import os
import sys
from dataclasses import replace
from pathlib import Path
from unittest.mock import AsyncMock

import pytest
from _subprocess_env import subprocess_env

from memtomem.config import Mem2MemConfig
from memtomem.indexing import budget_migration as migration
from memtomem.indexing import engine as engine_mod
from memtomem.models import Chunk, ChunkMetadata
from test_pre_image_bounded_read import _release_a_blocked_reader, needs_fifo


@pytest.fixture
async def reviewed(storage, tmp_path, monkeypatch):
    source = tmp_path / "source.md"
    source.write_text("# Heading\n\nReplacement body.\n")
    old = Chunk(
        content="Previous body.",
        metadata=ChunkMetadata(
            source_file=source,
            start_line=1,
            end_line=3,
            tags=("retained",),
            namespace="private",
            valid_from_unix=100,
            valid_to_unix=200,
        ),
    )
    await storage.upsert_chunks([old])
    config = Mem2MemConfig()
    config.indexing.memory_dirs = [tmp_path]
    monkeypatch.setattr(migration, "build_fresh_config", lambda **kw: config)
    manifest = {
        "manifest_id": "test",
        "config_hash": migration.digest(config.model_dump(mode="python")),
        "reindex": [
            {
                "source": str(source),
                "source_sha256": migration.source_hash(source),
                "state_hash": migration.state_hash(storage._get_db(), source),
            }
        ],
    }
    embedder = AsyncMock()
    embedder.dimension = 0
    embedder.model_name = "none"
    engine = migration.ReviewedEngine(storage, embedder, config.indexing, manifest=manifest)
    return engine, source, old, manifest


@pytest.mark.asyncio
async def test_receipt_and_metadata_commit_together(storage, reviewed):
    engine, source, old, manifest = reviewed
    result = await engine.index_file(source, force=True, path_scope="explicit")
    assert not result.errors
    after = await storage.list_chunks_by_source(source, limit=None)
    assert after
    assert all(c.metadata.namespace == "private" and "retained" in c.metadata.tags for c in after)
    assert all(c.metadata.valid_from_unix == 100 and c.metadata.valid_to_unix == 200 for c in after)
    assert storage._get_meta(engine.receipt_key(source)) == migration.state_hash(
        storage._get_db(), source
    )
    assert source.read_text() == "# Heading\n\nReplacement body.\n"


@pytest.mark.asyncio
async def test_stale_source_and_metadata_refused(storage, reviewed):
    engine, source, old, manifest = reviewed
    old.metadata = replace(old.metadata, tags=("concurrent-edit",))
    await storage.upsert_chunks([old])
    before = migration.state_hash(storage._get_db(), source)
    with pytest.raises(ValueError):
        await engine.index_file(source, force=True, path_scope="explicit")
    assert migration.state_hash(storage._get_db(), source) == before
    assert storage._get_meta(engine.receipt_key(source)) is None


@pytest.mark.asyncio
async def test_receipt_failure_rolls_back_chunk_replacement(storage, reviewed, monkeypatch):
    engine, source, old, manifest = reviewed
    before = migration.state_hash(storage._get_db(), source)

    async def fail(path):
        raise ValueError("simulated receipt failure")

    monkeypatch.setattr(engine, "_record_source_commit", fail)
    with pytest.raises(ValueError):
        await engine.index_file(source, force=True, path_scope="explicit")
    assert migration.state_hash(storage._get_db(), source) == before
    assert storage._get_meta(engine.receipt_key(source)) is None


@needs_fifo
@pytest.mark.asyncio
@pytest.mark.parametrize("when", ["before-the-pass", "before-the-receipt"])
async def test_a_pipe_at_the_source_is_refused_without_waiting(
    storage, reviewed, monkeypatch, when
):
    """The migration's own source checks run under the source lock too (#3844)."""
    engine, source, old, manifest = reviewed
    before = migration.state_hash(storage._get_db(), source)
    guards: list = []
    rescues: list[list[int]] = []

    def put_pipe() -> None:
        source.unlink()
        os.mkfifo(source)
        guards.append(_release_a_blocked_reader(source))
        rescues.append(guards[-1].__enter__())

    if when == "before-the-pass":
        put_pipe()
    else:
        record = engine._record_source_commit

        async def swapped(path):
            put_pipe()
            await record(path)

        monkeypatch.setattr(engine, "_record_source_commit", swapped)

    try:
        with pytest.raises(ValueError):
            await engine.index_file(source, force=True, path_scope="explicit")
    finally:
        for guard in guards:
            guard.__exit__(None, None, None)

    assert len(rescues) == 1
    assert rescues[0] == []
    assert migration.state_hash(storage._get_db(), source) == before
    assert storage._get_meta(engine.receipt_key(source)) is None


def test_a_source_past_the_index_limit_is_not_hashed(tmp_path, monkeypatch):
    source = tmp_path / "source.md"
    source.write_bytes(b"x" * 65)
    monkeypatch.setattr(engine_mod, "_MAX_INDEX_FILE_BYTES", 64)

    with pytest.raises(ValueError, match="index size limit"):
        migration.source_hash(source)


def test_ambiguous_metadata_is_not_flattened():
    old = [
        Chunk(content="a", metadata=ChunkMetadata(source_file=Path("a"), namespace=n))
        for n in ["one", "two"]
    ]
    with pytest.raises(ValueError, match="ambiguous"):
        migration.preserve_metadata([old[0]], old)


def test_configuration_hash_is_stable_across_process_hash_seeds():
    import subprocess
    import sys

    code = (
        "from memtomem.config import Mem2MemConfig; "
        "from memtomem.indexing.budget_migration import digest; "
        "print(digest(Mem2MemConfig().model_dump(mode='python')))"
    )
    results = [
        subprocess.check_output(
            [sys.executable, "-P", "-c", code],
            env=subprocess_env(PYTHONHASHSEED=str(seed)),
            text=True,
        )
        for seed in (1, 2, 17)
    ]
    assert len(set(results)) == 1


@pytest.fixture
def symbolic_budget_config(tmp_path, monkeypatch):
    from memtomem.embedding import profiles

    tokenizers = pytest.importorskip("tokenizers")
    tokenizer = tokenizers.Tokenizer(tokenizers.models.WordLevel({"[UNK]": 0}, unk_token="[UNK]"))
    path = tmp_path / "resolved-tokenizer.json"
    tokenizer.save(str(path))
    config = Mem2MemConfig(
        embedding={"provider": "onnx", "model": "multilingual-e5-small", "dimension": 384}
    )
    monkeypatch.setattr(profiles, "resolve_tokenizer", lambda identifier: path)
    return config, path


async def test_audit_uses_resolved_symbolic_tokenizer(storage, symbolic_budget_config):
    from memtomem.indexing.budget_audit import audit

    config, path = symbolic_budget_config
    db_path = Path(storage._get_db().execute("PRAGMA database_list").fetchone()[2])
    report = audit(db_path, config.indexing, set())
    assert report["tokenizer_sha256"] == migration.source_hash(path)
    assert report["budgets"]["model"] == 512


@pytest.fixture
async def preview_pair(storage, symbolic_budget_config, tmp_path):
    """A plan config over a store holding two ``.json`` sources, the one to refuse sorting first."""
    config, _ = symbolic_budget_config
    config.indexing.memory_dirs = [tmp_path]
    config.storage.sqlite_path = Path(
        storage._get_db().execute("PRAGMA database_list").fetchone()[2]
    )
    first, second = tmp_path / "a-refused.json", tmp_path / "b-healthy.json"
    first.write_bytes(b'{"a": 1}\n')
    second.write_bytes(b'{"b": 2}\n')
    await storage.upsert_chunks(
        [
            Chunk(content="x", metadata=ChunkMetadata(source_file=p, start_line=1, end_line=1))
            for p in (first, second)
        ]
    )
    return config, first, second


def _assert_only_the_first_is_refused(plan, refused_path, healthy_path, error):
    assert [Path(e["source"]).name for e in plan["reindex"]] == [
        refused_path.name,
        healthy_path.name,
    ]
    refused, healthy = plan["reindex"]
    assert refused["error"] == error
    assert "source_sha256" not in refused
    assert "error" not in healthy
    assert healthy["source_sha256"] == hashlib.sha256(healthy_path.read_bytes()).hexdigest()


@needs_fifo
async def test_the_plan_preview_refuses_a_pipe_without_waiting(preview_pair, monkeypatch):
    from memtomem.indexing import budget_audit

    config, piped, healthy = preview_pair
    piped.unlink()
    os.mkfifo(piped)
    guards: list = []
    rescues: list[list[int]] = []

    class ArmedEngine(budget_audit.IndexEngine):
        # ``audit`` builds this right before its preview loop, so none of the
        # rescue's grace second is spent on the work ahead of the read.
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            guards.append(_release_a_blocked_reader(piped))
            rescues.append(guards[-1].__enter__())

    monkeypatch.setattr(budget_audit, "IndexEngine", ArmedEngine)
    try:
        plan = migration.make_plan(config, set())
    finally:
        for guard in guards:
            guard.__exit__(None, None, None)

    assert len(rescues) == 1
    assert rescues[0] == []
    _assert_only_the_first_is_refused(plan, piped, healthy, "SourceNotRegular")


async def test_the_plan_preview_refuses_a_source_past_the_index_limit(preview_pair, monkeypatch):
    config, large, healthy = preview_pair
    large.write_bytes(b'"' + b"x" * 63 + b'"')
    monkeypatch.setattr(engine_mod, "_MAX_INDEX_FILE_BYTES", 64)
    read_whole: list[str] = []
    read_bytes = Path.read_bytes

    def recorded(path):
        read_whole.append(path.name)
        return read_bytes(path)

    with monkeypatch.context() as m:
        m.setattr(Path, "read_bytes", recorded)
        plan = migration.make_plan(config, set())

    # The reader's own bound is pinned in ``test_index_source_bounded_read.py``.
    assert large.name not in read_whole
    _assert_only_the_first_is_refused(plan, large, healthy, "SourceTooLarge")


async def test_migration_rejects_changed_resolved_tokenizer_before_backup(
    symbolic_budget_config, tmp_path
):
    config, path = symbolic_budget_config
    plan = {
        "policy": migration.POLICY_VERSION,
        "config_hash": migration.digest(config.model_dump(mode="python")),
        "tokenizer_sha256": "0" * 64,
    }
    plan["manifest_id"] = migration.digest(plan)
    with pytest.raises(ValueError, match="tokenizer changed"):
        await migration.apply_plan(config, plan, tmp_path / "report.json")
    assert not list(tmp_path.glob("before-budget-migration-*.db"))


async def test_migration_resolves_symbolic_tokenizer_before_database_validation(
    symbolic_budget_config, tmp_path
):
    config, path = symbolic_budget_config
    plan = {
        "policy": migration.POLICY_VERSION,
        "config_hash": migration.digest(config.model_dump(mode="python")),
        "tokenizer_sha256": migration.source_hash(path),
        "db_path": "changed-database",
    }
    plan["manifest_id"] = migration.digest(plan)
    with pytest.raises(ValueError, match="database path changed"):
        await migration.apply_plan(config, plan, tmp_path / "report.json")
    assert not list(tmp_path.glob("before-budget-migration-*.db"))


async def test_audit_cli_accepts_explicit_e5_budget_and_symbolic_tokenizer(
    storage, symbolic_budget_config, tmp_path, monkeypatch
):
    import json
    from memtomem.indexing import budget_audit

    config, tokenizer = symbolic_budget_config
    db_path = storage._get_db().execute("PRAGMA database_list").fetchone()[2]
    report = tmp_path / "audit.json"
    monkeypatch.setattr(
        "sys.argv",
        [
            "budget_audit",
            "--db",
            db_path,
            "--tokenizer",
            config.indexing.chunk_tokenizer_path,
            "--report",
            str(report),
            "--body-tokens",
            "384",
            "--context-tokens",
            "96",
            "--model-tokens",
            "512",
            "--input-prefix",
            "passage: ",
        ],
    )
    budget_audit.main()
    payload = json.loads(report.read_text())
    assert payload["budgets"] == {"body": 384, "context": 96, "model": 512}
    assert payload["tokenizer_sha256"] == migration.source_hash(tokenizer)


# ---- a ``file:`` sqlite_path (#4014) ---------------------------------------
#
# The backend refuses a ``file:`` spelling (#3977); resolved first, it became an
# absolute literal path the backend no longer recognised, and the migration
# planned, backed up and opened that file.


def _apply_inputs(config, db_path):
    """A plan that passes every check ``apply_plan`` makes before the database path."""
    plan = {
        "policy": migration.POLICY_VERSION,
        "config_hash": migration.digest(config.model_dump(mode="python")),
        "tokenizer_sha256": migration.TokenBudget(config.indexing).fingerprint,
        "db_path": str(db_path),
        "reindex": [],
    }
    plan["manifest_id"] = migration.digest(plan)
    return plan


def _refusal_text():
    from memtomem.storage.sqlite_backend import FILE_URI_STORE_REFUSAL

    return FILE_URI_STORE_REFUSAL


class _Reached(AssertionError):
    pass


def _forbid(monkeypatch, *names):
    reached: list[str] = []

    def stub(name):
        def call(*args, **kwargs):
            reached.append(name)
            raise _Reached(name)

        return call

    for name in names:
        monkeypatch.setattr(migration, name, stub(name))
    monkeypatch.setattr(migration.os, "open", stub("os.open"))
    monkeypatch.setattr(migration.sqlite3, "connect", stub("sqlite3.connect"))
    return reached


async def test_a_file_uri_store_is_refused_before_the_plan_opens_anything(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    config = Mem2MemConfig()
    config.storage.sqlite_path = Path("file:x.db")
    reached = _forbid(monkeypatch, "audit")
    with pytest.raises(ValueError) as excinfo:
        migration.make_plan(config, set())
    assert str(excinfo.value) == _refusal_text()
    assert reached == []


async def test_a_file_uri_store_is_refused_before_apply_hashes_or_creates_anything(
    symbolic_budget_config, tmp_path, monkeypatch
):
    config, _ = symbolic_budget_config
    monkeypatch.chdir(tmp_path)
    config.storage.sqlite_path = Path("file:x.db")
    plan = _apply_inputs(config, (tmp_path / "file:x.db").resolve())
    reached = _forbid(monkeypatch, "TokenBudget")

    def no_components(*args, **kwargs):
        reached.append("create_components")
        raise _Reached("create_components")

    monkeypatch.setattr("memtomem.runtime.components.create_components", no_components)
    with pytest.raises(ValueError) as excinfo:
        await migration.apply_plan(config, plan, tmp_path / "report.json")
    assert str(excinfo.value) == _refusal_text()
    assert reached == []
    assert not list(tmp_path.glob("before-budget-migration-*.db"))


async def test_a_home_that_expands_to_a_file_uri_is_refused(tmp_path, monkeypatch):
    """The backend checks the expanded spelling, so the migration does too."""
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("HOME", "file:profile")
    monkeypatch.setenv("USERPROFILE", "file:profile")
    config = Mem2MemConfig()
    config.storage.sqlite_path = Path("~/store.db")
    assert str(config.storage.sqlite_path.expanduser()).startswith("file:")
    reached = _forbid(monkeypatch, "audit")
    with pytest.raises(ValueError) as excinfo:
        migration.make_plan(config, set())
    assert str(excinfo.value) == _refusal_text()
    assert reached == []


def _literal_file_uri_store(storage, tmp_path, monkeypatch):
    """A real store at ``<cwd>/file:x.db``: what the spelling named once resolved."""
    import sqlite3

    work = tmp_path / "work"
    work.mkdir()
    monkeypatch.chdir(work)
    literal = work / "file:x.db"
    with sqlite3.connect(literal) as dst:
        storage._get_db().backup(dst)
    return literal


_NO_COLON = pytest.mark.skipif(
    sys.platform == "win32", reason="':' cannot appear in a Windows file name"
)


@_NO_COLON
async def test_a_store_at_the_literal_file_uri_name_is_not_planned(
    storage, symbolic_budget_config, tmp_path, monkeypatch
):
    config, _ = symbolic_budget_config
    _literal_file_uri_store(storage, tmp_path, monkeypatch)
    config.storage.sqlite_path = Path("file:x.db")
    with pytest.raises(ValueError) as excinfo:
        migration.make_plan(config, set())
    assert str(excinfo.value) == _refusal_text()


@_NO_COLON
async def test_a_store_at_the_literal_file_uri_name_is_not_backed_up(
    storage, symbolic_budget_config, tmp_path, monkeypatch
):
    config, _ = symbolic_budget_config
    literal = _literal_file_uri_store(storage, tmp_path, monkeypatch)
    config.storage.sqlite_path = Path("file:x.db")
    plan = _apply_inputs(config, literal.resolve())
    with pytest.raises(ValueError) as excinfo:
        await migration.apply_plan(config, plan, tmp_path / "report.json")
    assert str(excinfo.value) == _refusal_text()
    assert not list(tmp_path.glob("before-budget-migration-*.db"))


async def test_apply_resolves_the_path_it_checked(symbolic_budget_config, tmp_path, monkeypatch):
    """A second expansion after the check could name a ``file:`` path it never checked."""
    config, _ = symbolic_budget_config
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    config.storage.sqlite_path = Path("~/store.db")
    real_budget = migration.TokenBudget

    def budget_then_home_moves(*args, **kwargs):
        budget = real_budget(*args, **kwargs)
        monkeypatch.setenv("HOME", "file:profile")
        monkeypatch.setenv("USERPROFILE", "file:profile")
        return budget

    # The manifest names what a second expansion would resolve to.
    plan = _apply_inputs(config, (tmp_path / "file:profile" / "store.db").resolve())
    monkeypatch.setattr(migration, "TokenBudget", budget_then_home_moves)
    with pytest.raises(ValueError, match="database path changed"):
        await migration.apply_plan(config, plan, tmp_path / "report.json")
    assert not list(tmp_path.glob("before-budget-migration-*.db"))


@pytest.mark.parametrize("mode", ["plan", "apply"])
def test_the_cli_reports_a_nul_in_the_store_path_as_a_usage_error(
    tmp_path, monkeypatch, capsys, mode
):
    config = Mem2MemConfig()
    config.storage.sqlite_path = Path(str(tmp_path / "store\x00.db"))
    monkeypatch.setattr(migration, "build_fresh_config", lambda **kw: config)
    monkeypatch.setattr(
        "sys.argv",
        ["budget_migration", mode, "--manifest", str(tmp_path / "absent.json")],
    )
    with pytest.raises(SystemExit) as excinfo:
        migration.main()
    assert excinfo.value.code == 2
    assert "storage.sqlite_path contains a NUL character" in capsys.readouterr().err
    assert not (tmp_path / "absent.json").exists()


@pytest.mark.skipif(
    sys.platform == "win32", reason="Windows expands any ~user without looking it up"
)
@pytest.mark.parametrize("value", ["~nosuchuser-memtomem-4014/store.db", "~bad\ud800user/store.db"])
def test_the_cli_reports_an_unexpandable_store_path_as_a_usage_error(
    tmp_path, monkeypatch, capsys, value
):
    config = Mem2MemConfig()
    config.storage.sqlite_path = Path(value)
    monkeypatch.setattr(migration, "build_fresh_config", lambda **kw: config)
    monkeypatch.setattr(
        "sys.argv",
        ["budget_migration", "apply", "--manifest", str(tmp_path / "absent.json")],
    )
    with pytest.raises(SystemExit) as excinfo:
        migration.main()
    assert excinfo.value.code == 2
    err = capsys.readouterr().err
    assert "storage.sqlite_path cannot be expanded to a path" in err
    assert "nosuchuser" not in err
    assert "bad" not in err


def test_the_cli_refuses_a_file_uri_store_before_reading_the_manifest(
    tmp_path, monkeypatch, capsys
):
    config = Mem2MemConfig()
    config.storage.sqlite_path = Path("file:x.db")
    monkeypatch.setattr(migration, "build_fresh_config", lambda **kw: config)
    monkeypatch.setattr(
        "sys.argv",
        [
            "budget_migration",
            "apply",
            "--manifest",
            str(tmp_path / "absent.json"),
            "--report",
            str(tmp_path / "report.json"),
        ],
    )
    with pytest.raises(SystemExit) as excinfo:
        migration.main()
    assert excinfo.value.code == 2
    assert _refusal_text() in capsys.readouterr().err


async def test_a_relative_store_applied_from_another_directory_is_refused(
    symbolic_budget_config, tmp_path, monkeypatch
):
    config, _ = symbolic_budget_config
    planned_in, applied_in = tmp_path / "a", tmp_path / "b"
    planned_in.mkdir()
    applied_in.mkdir()
    config.storage.sqlite_path = Path("rel.db")
    plan = _apply_inputs(config, (planned_in / "rel.db").resolve())
    monkeypatch.chdir(applied_in)
    with pytest.raises(ValueError, match="database path changed"):
        await migration.apply_plan(config, plan, tmp_path / "report.json")
    assert not list(tmp_path.glob("before-budget-migration-*.db"))


@pytest.mark.asyncio
@pytest.mark.parametrize("recreated", [True, False])
async def test_missing_parent_pass_reads_no_source_bytes(storage, reviewed, monkeypatch, recreated):
    """A pass entered without the file's flock, because the parent directory was
    gone, never reads the reviewed source: one a writer recreates meanwhile is
    refused for a retry, one still missing fails as before (#4296)."""
    import shutil

    engine, _, _, manifest = reviewed
    source = Path(manifest["reindex"][0]["source"]).parent / "gone" / "source.md"
    source.parent.mkdir()
    source.write_text("# Heading\n\nReplacement body.\n")
    old = Chunk(
        content="Previous body.",
        metadata=ChunkMetadata(source_file=source, start_line=1, end_line=3, namespace="private"),
    )
    await storage.upsert_chunks([old])
    entry = {
        "source": str(source),
        "source_sha256": migration.source_hash(source),
        "state_hash": migration.state_hash(storage._get_db(), source),
    }
    engine.entries[str(source)] = entry
    shutil.rmtree(source.parent)
    before = migration.state_hash(storage._get_db(), source)

    reads: list[Path] = []
    real_read = engine_mod._read_source_bytes

    def counting_read(path, *args, **kwargs):
        reads.append(Path(path))
        return real_read(path, *args, **kwargs)

    monkeypatch.setattr(migration, "_read_source_bytes", counting_read)
    monkeypatch.setattr(engine_mod, "_read_source_bytes", counting_read)

    real_snapshot = storage.source_hold_snapshot

    async def recreating_snapshot(source_file, *, as_stored=False):
        if recreated and not source.exists():
            # Another writer recreates the source while the unlocked pass awaits.
            source.parent.mkdir()
            source.write_text("# Heading\n\nWritten by another writer.\n")
        return await real_snapshot(source_file, as_stored=as_stored)

    monkeypatch.setattr(storage, "source_hold_snapshot", recreating_snapshot)

    if recreated:
        expected = pytest.raises(TimeoutError, match="became present while indexing without")
    else:
        expected = pytest.raises(FileNotFoundError)
    with expected:
        await engine.index_file(source, force=True, path_scope="explicit")

    assert reads == []
    assert migration.state_hash(storage._get_db(), source) == before
    assert storage._get_meta(engine.receipt_key(source)) is None


@pytest.mark.asyncio
async def test_missing_parent_pass_stat_error_is_refused_for_retry(storage, reviewed, monkeypatch):
    """A stat error other than "missing" in a missing-only pass is refused with
    the base pass's retryable refusal, not raised raw, and reads no bytes (#4296)."""
    import errno
    import shutil

    engine, _, _, manifest = reviewed
    source = Path(manifest["reindex"][0]["source"]).parent / "gone" / "source.md"
    source.parent.mkdir()
    source.write_text("# Heading\n\nReplacement body.\n")
    old = Chunk(
        content="Previous body.",
        metadata=ChunkMetadata(source_file=source, start_line=1, end_line=3, namespace="private"),
    )
    await storage.upsert_chunks([old])
    engine.entries[str(source)] = {
        "source": str(source),
        "source_sha256": migration.source_hash(source),
        "state_hash": migration.state_hash(storage._get_db(), source),
    }
    shutil.rmtree(source.parent)
    before = migration.state_hash(storage._get_db(), source)

    reads: list[Path] = []
    real_read = engine_mod._read_source_bytes

    def counting_read(path, *args, **kwargs):
        reads.append(Path(path))
        return real_read(path, *args, **kwargs)

    monkeypatch.setattr(migration, "_read_source_bytes", counting_read)
    monkeypatch.setattr(engine_mod, "_read_source_bytes", counting_read)

    real_snapshot = storage.source_hold_snapshot
    real_stat = Path.stat
    failing = False

    async def arming_snapshot(source_file, *, as_stored=False):
        nonlocal failing
        failing = True
        return await real_snapshot(source_file, as_stored=as_stored)

    def stat(self, *args, **kwargs):
        if failing and self == source:
            raise PermissionError(errno.EACCES, "denied", str(self))
        return real_stat(self, *args, **kwargs)

    monkeypatch.setattr(storage, "source_hold_snapshot", arming_snapshot)
    monkeypatch.setattr(Path, "stat", stat)

    with pytest.raises(TimeoutError, match="could not be verified missing") as caught:
        await engine.index_file(source, force=True, path_scope="explicit")
    assert isinstance(caught.value.__cause__, PermissionError)
    assert reads == []
    assert migration.state_hash(storage._get_db(), source) == before
    assert storage._get_meta(engine.receipt_key(source)) is None
