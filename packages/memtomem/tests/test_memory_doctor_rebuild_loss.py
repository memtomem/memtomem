"""``mm memory doctor``: what a rebuild from the files would not restore (#4343).

``rebuild_namespace`` is checked against its own claim: the same tree is indexed
into an empty database and the namespaces stored there are compared with the
ones the report named.
"""

from __future__ import annotations

import json
import re
import sqlite3
from collections.abc import Callable
from pathlib import Path

import pytest
from click.testing import CliRunner

import memtomem.cli.memory_doctor_cmd as mod
from memtomem.cli import cli
from memtomem.config import Mem2MemConfig, NamespaceConfig, NamespacePolicyRule
from memtomem.indexing.namespace_resolver import NamespaceDecision
from memtomem.models import ORIGIN_CONSOLIDATION_POLICY
from memtomem.server.component_factory import close_components, create_components
from memtomem.storage.sqlite_helpers import norm_path
from test_memory_doctor import _insert_chunk

_BODY = "# Note\n\nThe deploy pipeline uses blue-green with a five minute bake.\n"


@pytest.fixture
async def store(tmp_path, monkeypatch):
    """``await store(name, **indexing)`` opens a real BM25-only stack over ``memories/``."""
    from helpers import isolate_memtomem_env

    isolate_memtomem_env(monkeypatch)
    opened = []

    async def open_(name: str, dirs: list[Path], namespace: NamespaceConfig | None = None, **idx):
        config = Mem2MemConfig()
        config.storage.sqlite_path = tmp_path / f"{name}.db"
        config.indexing.memory_dirs = dirs
        config.embedding.dimension = 1024
        config.search.enable_dense = False
        if namespace is not None:
            config.namespace = namespace
        for key, value in idx.items():
            setattr(config.indexing, key, value)
        comp = await create_components(config, load_ambient_config=False)
        opened.append(comp)
        return comp

    yield open_
    for comp in opened:
        await close_components(comp)


def _report(comp, inspect: Path):
    (report,) = [
        r
        for r in mod._gather_reports(config=comp.config, inspect_dirs=[inspect])
        if not r.path.startswith("(")
    ]
    return report


def _fake_key() -> str:
    return "AKIA" + "IOSFODNN7" + "EXAMPLE"


def _dir_findings(comp, inspect: Path, check: str) -> list[str]:
    return [item for f in _report(comp, inspect).findings if f.check == check for item in f.items]


def _moves(comp, inspect: Path) -> dict[str, str]:
    """``{relative path: "stored -> rebuilt"}`` of the finding."""
    return dict(item.split(": ", 1) for item in _dir_findings(comp, inspect, "rebuild_namespace"))


def _state(comp, inspect: Path):
    found = [
        (r.path, f)
        for r in mod._gather_reports(config=comp.config, inspect_dirs=[inspect])
        for f in r.findings
        if f.check == "db_only_state"
    ]
    assert len(found) <= 1
    return found[0] if found else None


def _stored(comp) -> dict[str, set[str]]:
    out: dict[str, set[str]] = {}
    for source, namespace in comp.storage._get_db().execute(
        "SELECT source_file, namespace FROM chunks"
    ):
        out.setdefault(source, set()).add(namespace)
    return out


async def _rebuild(comp, root: Path, *, blocked: tuple[str, ...] = ()) -> None:
    """Index ``root`` through the streaming path, the one ``mm index`` runs.

    No file may fail: only the ``blocked`` ones are refused, and by the guard.
    """
    events = [event async for event in comp.index_engine.index_path_stream(root)]
    done = events[-1]
    assert done["type"] == "complete"
    assert not done["retryable_errors"]
    assert [Path(path).name for path in done["blocked_paths"]] == list(blocked)
    assert len(done["errors"]) == len(blocked), done["errors"]


def _sql(comp, sql: str, *params: object) -> None:
    db = comp.storage._get_db()
    db.execute(sql, params)
    db.commit()


def _day_file(namespace: str) -> str:
    from memtomem.memory_scope import day_file_name

    return day_file_name(namespace, "default", date_str="2026-11-04")


# ── rebuild_namespace ───────────────────────────────────────────────

_CONFIGS: dict[str, tuple[Callable[[], NamespaceConfig], dict[str, str]]] = {
    "stock": (
        NamespaceConfig,
        {"plain.md": "default", "sub/deep.md": "default", "DAY": "shared:team"},
    ),
    "default-namespace": (
        lambda: NamespaceConfig(default_namespace="home"),
        {"plain.md": "home", "sub/deep.md": "home", "DAY": "shared:team"},
    ),
    "empty-default": (
        lambda: NamespaceConfig(default_namespace=""),
        {"plain.md": "default", "sub/deep.md": "default", "DAY": "shared:team"},
    ),
    "auto-ns": (
        lambda: NamespaceConfig(enable_auto_ns=True),
        {"plain.md": "default", "sub/deep.md": "sub", "DAY": "shared:team"},
    ),
    "rule": (
        lambda: NamespaceConfig(rules=[NamespacePolicyRule(path_glob="**/sub/**", namespace="r")]),
        {"plain.md": "default", "sub/deep.md": "r", "DAY": "shared:team"},
    ),
}


@pytest.mark.parametrize("name", sorted(_CONFIGS))
async def test_the_named_namespace_is_the_one_a_rebuild_stores(store, tmp_path, name):
    make, expected = _CONFIGS[name]
    expected = {k.replace("DAY", _day_file("shared:team")): v for k, v in expected.items()}
    root = tmp_path / "memories"
    (root / "sub").mkdir(parents=True)
    for rel in expected:
        (root / rel).write_text(_BODY, encoding="utf-8")

    comp = await store("live", [root], make())
    stats = await comp.index_engine.index_path(root, namespace="held")
    assert not stats.errors
    assert set(map(frozenset, _stored(comp).values())) == {frozenset({"held"})}
    assert {k.replace("\\", "/"): v for k, v in _moves(comp, root).items()} == {
        rel: f"held -> {ns}" for rel, ns in expected.items()
    }

    fresh = await store("fresh", [root], make())
    await _rebuild(fresh, root)
    assert _stored(fresh) == {norm_path(root / rel): {ns} for rel, ns in expected.items()}
    # The rebuilt store has nothing to report about itself.
    assert _moves(fresh, root) == {}


async def test_a_rename_in_the_database_is_reported_and_undoing_it_is_not(store, tmp_path):
    root = tmp_path / "memories"
    root.mkdir()
    note = _day_file("shared:team")
    (root / note).write_text(_BODY, encoding="utf-8")
    comp = await store("live", [root])
    await comp.index_engine.index_path(root)
    assert _moves(comp, root) == {}

    await comp.storage.rename_namespace("shared:team", "shared:new")
    assert _moves(comp, root) == {note: "shared:new -> shared:team"}
    (finding,) = [f for f in _report(comp, root).findings if f.check == "rebuild_namespace"]
    assert "could not be compared" not in finding.summary
    # Nothing on disk moved, so staleness has nothing to say.
    assert _dir_findings(comp, root, "stale_index") == []

    await comp.storage.rename_namespace("shared:new", "shared:team")
    assert _moves(comp, root) == {}


async def test_a_file_holding_several_namespaces_lists_them_all(store, tmp_path):
    root = tmp_path / "memories"
    root.mkdir()
    note = root / "mixed.md"
    note.write_text(_BODY, encoding="utf-8")
    comp = await store("live", [root])
    await comp.index_engine.index_path(root)
    _insert_chunk(comp.storage, chunk_id="extra", source_file=note)
    # One of the two is already the rebuilt namespace; the other still is not.
    _sql(comp, "UPDATE chunks SET namespace = 'aaa' WHERE id = 'extra'")
    assert _moves(comp, root) == {"mixed.md": "aaa, default -> default"}


async def test_a_nested_root_reports_only_its_own_files(store, tmp_path):
    root = tmp_path / "memories"
    child = root / "child"
    child.mkdir(parents=True)
    (root / "p.md").write_text(_BODY, encoding="utf-8")
    (child / "c.md").write_text(_BODY, encoding="utf-8")
    comp = await store("live", [root, child], NamespaceConfig(enable_auto_ns=True))
    await comp.index_engine.index_path(root, namespace="held")
    assert _moves(comp, root) == {"p.md": "held -> default"}
    # ``child`` is a root, so its folder name is no namespace even when the
    # run is scoped to it.
    assert _moves(comp, child) == {"c.md": "held -> default"}


async def test_files_a_rebuild_writes_no_row_for_are_not_listed(store, tmp_path):
    """Blocked and empty files keep their rows today and get none from a rebuild."""
    root = tmp_path / "memories"
    root.mkdir()
    texts = {
        "ok.md": _BODY,
        "heading.md": "# Only a heading\n",
        "blocked.md": f"# K\n\naws_access_key_id = {_fake_key()}\n",
        "exempt.md": "---\nredaction: documents-patterns\n---\n\nMatches `api_key=` alone.\n",
        "empty.md": "",
        "blank.md": "\n\n",
    }
    comp = await store("live", [root])
    for name, text in texts.items():
        (root / name).write_text(text, encoding="utf-8")
        _insert_chunk(comp.storage, chunk_id=name, source_file=root / name)
    _sql(comp, "UPDATE chunks SET namespace = 'held'")

    fresh = await store("fresh", [root])
    await _rebuild(fresh, root, blocked=("blocked.md",))
    rebuilt = {Path(source).name for source in _stored(fresh)}
    assert rebuilt == {"ok.md", "heading.md", "exempt.md"}  # what the files really give
    assert set(_moves(comp, root)) == rebuilt


@pytest.mark.requires_symlinks
async def test_a_link_is_judged_as_the_file_it_names(store, tmp_path):
    # Discovery goes by the link's name, so a link to the excluded MEMORY.md is found.
    root = tmp_path / ".claude" / "projects" / "-proj" / "memory"
    targets = {
        "to_text.md": root / "plain.txt",
        "to_excluded.md": root / "MEMORY.md",
        "to_day.md": root / "days" / _day_file("shared:team"),
    }
    (root / "days").mkdir(parents=True)
    for link, target in targets.items():
        target.write_text(_BODY, encoding="utf-8")
        (root / link).symlink_to(target)
    comp = await store("live", [root])
    for i, target in enumerate(targets.values()):
        _insert_chunk(comp.storage, chunk_id=f"c{i}", source_file=target)
    _sql(comp, "UPDATE chunks SET namespace = 'held'")

    fresh = await store("fresh", [root])
    await _rebuild(fresh, root)
    assert _stored(fresh) == {norm_path(targets["to_day.md"]): {"shared:team"}}
    # Discovery may name the day file by either path; it is listed once.
    assert list(_moves(comp, root).values()) == ["held -> shared:team"]


@pytest.mark.requires_symlinks
async def test_a_link_moved_since_discovery_is_skipped(store, tmp_path):
    root = tmp_path / "memories"
    root.mkdir()
    one, two, link = root / "one.md", root / "two.md", root / "link.md"
    for target in (one, two):
        target.write_text(_BODY, encoding="utf-8")
    link.symlink_to(one)
    comp = await store("live", [root])
    engine, key = mod._build_discovery_engine(comp.config), norm_path(link)
    rest = (mod._rechunk(engine, link).writes_rows, frozenset())
    assert mod._rebuild_namespace(engine, link, key, *rest) == "default"

    link.unlink()
    link.symlink_to(two)
    assert mod._rebuild_namespace(engine, link, key, *rest) is None


async def test_a_path_that_differs_only_in_case_is_judged_as_a_link(store, tmp_path, monkeypatch):
    """On Windows ``Path`` equality would call the two the same file."""
    from memtomem.storage import sqlite_helpers

    note = tmp_path / "n.md"
    note.write_text(_BODY, encoding="utf-8")
    comp = await store("live", [tmp_path])
    engine = mod._build_discovery_engine(comp.config)
    monkeypatch.setattr(engine, "discover_indexable_files", lambda _path, **_kw: [])
    args = (engine, note, norm_path(note), True, frozenset())
    assert mod._rebuild_namespace(*args) == "default"
    monkeypatch.setattr(sqlite_helpers, "same_resolution", lambda _a, _b: False)
    assert mod._rebuild_namespace(*args) is None


async def test_a_link_target_that_cannot_be_checked_gives_no_namespace_verdict(
    store, tmp_path, monkeypatch
):
    """#4438: "writes no row" is an answer, and a denied ``stat`` is not one."""
    from memtomem.storage import sqlite_helpers

    note = tmp_path / "n.md"
    note.write_text(_BODY, encoding="utf-8")
    comp = await store("live", [tmp_path])
    engine = mod._build_discovery_engine(comp.config)

    def denied(path, *, unchecked):
        unchecked.append((path, "PermissionError"))
        return []

    monkeypatch.setattr(engine, "discover_indexable_files", denied)
    monkeypatch.setattr(sqlite_helpers, "same_resolution", lambda _a, _b: False)
    with pytest.raises(mod._TargetUnchecked):
        mod._rebuild_namespace(engine, note, norm_path(note), True, frozenset())


async def test_a_file_with_no_namespace_verdict_is_counted_as_not_compared(
    store, tmp_path, monkeypatch
):
    root = tmp_path / "memories"
    root.mkdir()
    (root / "n.md").write_text(_BODY, encoding="utf-8")
    comp = await store("live", [root])
    await comp.index_engine.index_path(root, namespace="held")

    def unchecked(*_args):
        raise mod._TargetUnchecked

    monkeypatch.setattr(mod, "_rebuild_namespace", unchecked)
    (finding,) = [f for f in _report(comp, root).findings if f.check == "rebuild_namespace"]
    assert finding.items == []
    assert "1 indexed file(s) could not be compared" in finding.summary


@pytest.mark.parametrize("unreadable", ["line number", "every state"])
async def test_a_namespace_is_reported_when_staleness_cannot_be_judged(
    store, tmp_path, monkeypatch, unreadable
):
    root = tmp_path / "memories"
    root.mkdir()
    (root / "n.md").write_text(_BODY, encoding="utf-8")
    comp = await store("live", [root])
    await comp.index_engine.index_path(root, namespace="held")
    if unreadable == "line number":
        _sql(comp, "UPDATE chunks SET start_line = 'junk'")
    else:
        monkeypatch.setattr(mod, "_read_chunk_states", lambda *_a: None)
    assert _moves(comp, root) == {"n.md": "held -> default"}
    assert _dir_findings(comp, root, "stale_index") == []


async def test_a_file_emptied_by_the_staleness_read_is_only_uncovered(store, tmp_path, monkeypatch):
    root = tmp_path / "memories"
    root.mkdir()
    (root / "n.md").write_text(_BODY, encoding="utf-8")
    comp = await store("live", [root])
    await comp.index_engine.index_path(root, namespace="held")
    (root / "n.md").write_text(_BODY + "\nEdited since.\n", encoding="utf-8")
    real = mod._read_source_state

    def emptied(db_path, key):
        _sql(comp, "DELETE FROM chunks")
        return real(db_path, key)

    monkeypatch.setattr(mod, "_read_source_state", emptied)
    report = _report(comp, root)
    assert [f.check for f in report.findings] == ["db_coverage"]


@pytest.mark.requires_symlinks
async def test_text_the_guard_reads_through_an_escape_stays_out_of_the_log(store, tmp_path, caplog):
    root = tmp_path / "memories"
    root.mkdir()
    canary = "CANARY" + "q" * 25
    conf, link = root / "conf.yaml", root / "link.md"
    conf.write_text(f"ok: 1\nbroken: api\\u005fkey: {canary}\n", encoding="utf-8")
    link.symlink_to(conf)
    comp = await store("live", [root])
    engine = mod._build_discovery_engine(comp.config)
    caplog.set_level("DEBUG")
    # Control: chunked without the mute, the parser error does quote the line.
    engine.chunk_content(conf, conf.read_text(encoding="utf-8"))
    assert canary in caplog.text
    caplog.clear()

    assert mod._rechunk(engine, conf).decision == "blocked"
    via_link = (engine, link, norm_path(conf), True, frozenset())
    assert mod._rebuild_namespace(*via_link) is None
    assert canary not in caplog.text


async def test_a_namespace_cannot_write_its_own_report_lines(store, tmp_path, monkeypatch):
    root = tmp_path / "memories"
    root.mkdir()
    (root / "n.md").write_text(_BODY, encoding="utf-8")
    comp = await store("live", [root])
    await comp.index_engine.index_path(root, namespace="a\n  forged\x1b[31m")
    monkeypatch.setattr(mod, "_load_config_read_only", lambda: comp.config)
    human = CliRunner().invoke(cli, ["memory", "doctor"], color=True)
    assert "      - n.md: a\\x0a  forged\\x1b[31m -> default\n" in human.stdout


@pytest.mark.parametrize(
    ("change", "listed", "uncovered"),
    [
        ("UPDATE chunks SET namespace = 'default'", {}, []),
        ("UPDATE chunks SET namespace = 'other'", {"n.md": "other -> default"}, []),
        ("DELETE FROM chunks", {}, ["n.md"]),
    ],
    ids=["restored", "moved-again", "emptied"],
)
@pytest.mark.parametrize("reader", ["_read_chunk_states", "_read_dir_namespaces"])
async def test_the_store_changes_while_the_report_runs(
    store, tmp_path, monkeypatch, reader, change, listed, uncovered
):
    """``cold_candidate`` is in the expected set: a file with no rows is not cold."""
    root = tmp_path / "memories"
    root.mkdir()
    (root / "n.md").write_text(_BODY, encoding="utf-8")
    comp = await store("live", [root])
    await comp.index_engine.index_path(root, namespace="held")
    real = getattr(mod, reader)

    def changed_first(*args):
        _sql(comp, change)
        return real(*args)

    monkeypatch.setattr(mod, reader, changed_first)
    report = _report(comp, root)
    by = {f.check: f.items for f in report.findings}
    assert dict(i.split(": ", 1) for i in by.pop("rebuild_namespace", [])) == listed
    assert by.pop("db_coverage", []) == uncovered
    assert list(by) == ([] if uncovered else ["cold_candidate"])
    assert report.db_covered == 1 - len(uncovered)


@pytest.mark.requires_symlinks
async def test_rows_under_an_older_path_spelling_are_not_taken_for_deleted(store, tmp_path):
    root = tmp_path / "memories"
    root.mkdir()
    (root / "n.md").write_text(_BODY, encoding="utf-8")
    (tmp_path / "alias").symlink_to(root, target_is_directory=True)
    comp = await store("live", [root])
    await comp.index_engine.index_path(root, namespace="held")
    _sql(comp, "UPDATE chunks SET source_file = ?", str(tmp_path / "alias" / "n.md"))
    report = _report(comp, root)
    assert report.db_covered == 1
    assert [f.check for f in report.findings] == ["rebuild_namespace", "cold_candidate"]
    assert report.findings[0].items == []
    assert report.findings[0].summary.endswith("; 1 indexed file(s) could not be compared")


async def test_a_failed_namespace_read_is_not_taken_for_deleted_rows(store, tmp_path, monkeypatch):
    root = tmp_path / "memories"
    root.mkdir()
    (root / "n.md").write_text(_BODY, encoding="utf-8")
    comp = await store("live", [root])
    await comp.index_engine.index_path(root, namespace="held")
    monkeypatch.setattr(mod, "_read_dir_namespaces", lambda *_a: None)
    report = _report(comp, root)
    assert [f.check for f in report.findings] == ["rebuild_namespace", "cold_candidate"]
    assert report.findings[0].items == []
    assert report.findings[0].summary.endswith("; 1 indexed file(s) could not be compared")
    assert report.db_covered == 1


@pytest.mark.parametrize("found_by", ["loop", "last read", "loop, last read fails"])
async def test_a_drifted_file_either_read_finds_emptied_is_only_uncovered(
    store, tmp_path, monkeypatch, found_by
):
    root = tmp_path / "memories"
    root.mkdir()
    note = root / "n.md"
    note.write_text(_BODY, encoding="utf-8")
    comp = await store("live", [root])
    await comp.index_engine.index_path(root, namespace="held")
    note.write_text(_BODY + "\nEdited since.\n", encoding="utf-8")
    if found_by != "last read":  # the rows are back by the last read, or it fails
        monkeypatch.setattr(mod, "_read_source_state", lambda *_a: {})
    if found_by == "loop, last read fails":
        monkeypatch.setattr(mod, "_read_dir_namespaces", lambda *_a: None)
    elif found_by == "last read":
        real = mod._read_dir_namespaces

        def deleted_first(*args):
            _sql(comp, "DELETE FROM chunks")
            return real(*args)

        monkeypatch.setattr(mod, "_read_dir_namespaces", deleted_first)
    report = _report(comp, root)
    assert [f.check for f in report.findings] == ["db_coverage"]
    assert report.db_covered == 0


async def test_a_file_blocked_while_the_report_runs_is_not_also_moved(store, tmp_path, monkeypatch):
    root = tmp_path / "memories"
    root.mkdir()
    note = root / "n.md"
    note.write_text(_BODY, encoding="utf-8")
    comp = await store("live", [root])
    await comp.index_engine.index_path(root, namespace="held")
    note.write_text(_BODY + "\nEdited since.\n", encoding="utf-8")
    real = mod._read_source_state

    def reindexed_then_blocked(db_path, key):
        _sql(comp, "UPDATE chunks SET content_hash = 'later'")
        note.write_text("# K\n\naws_access_key_id = " + _fake_key() + "\n", encoding="utf-8")
        return real(db_path, key)

    monkeypatch.setattr(mod, "_read_source_state", reindexed_then_blocked)
    checks = [f.check for f in _report(comp, root).findings]
    assert checks == ["stale_index_blocked", "cold_candidate"]


@pytest.mark.requires_symlinks
async def test_a_looping_project_dir_does_not_end_the_report(store, tmp_path):
    """The scope of a project-shaped file cannot be told beside such a directory."""
    root = tmp_path / "memories"
    shaped = root / ".memtomem" / "memories"
    shaped.mkdir(parents=True)
    for note in (shaped / "p.md", root / "n.md"):
        note.write_text(_BODY, encoding="utf-8")
    comp = await store("live", [root])
    for i, note in enumerate((shaped / "p.md", root / "n.md")):
        _insert_chunk(comp.storage, chunk_id=f"c{i}", source_file=note, access_count=1)
    _sql(comp, "UPDATE chunks SET namespace = 'held'")
    loop = tmp_path / "proj" / ".memtomem" / "memories"
    loop.parent.mkdir(parents=True)
    loop.symlink_to(loop)
    comp.config.indexing.project_memory_dirs = [loop]
    assert mod._rechunk(mod._build_discovery_engine(comp.config), shaped / "p.md").chunks is None
    assert _moves(comp, root) == {"n.md": "held -> default"}
    assert _state(comp, root)[1].items == ["chunks with access counts: 2"]


async def test_a_mixed_day_file_without_force_takes_the_rules_and_no_name_flag(
    store, tmp_path, monkeypatch
):
    """The branch that shared a ``return`` with the no-rows case before the split."""
    rule = NamespacePolicyRule(path_glob="**", namespace="ruled")
    comp = await store("live", [tmp_path], NamespaceConfig(rules=[rule]))

    async def two(*_args, **_kwargs):
        return ["aaa", "bbb"]

    monkeypatch.setattr(comp.storage, "namespaces_for_source", two)
    undecodable = tmp_path / "2026-11-04--shared-team-0000000000000000.md"
    decision = await comp.index_engine._namespace_decision(
        undecodable, new_source_namespace="bound"
    )
    assert decision == NamespaceDecision(target="ruled", stored=("aaa", "bbb"), reason="resolved")


# ── db_only_state ───────────────────────────────────────────────────


async def _seed_state(comp, root: Path) -> None:
    for i in range(4):
        _insert_chunk(comp.storage, chunk_id=f"c{i}", source_file=root / f"{i}.md")
    now = "2026-12-01T00:00:00"
    _sql(comp, "UPDATE chunks SET access_count = 9 WHERE id IN ('c0', 'c1', 'c2')")
    _sql(comp, "UPDATE chunks SET use_count = 5 WHERE id IN ('c0', 'c1')")
    _sql(comp, "UPDATE chunks SET importance_score = 0.4 WHERE id = 'c0'")
    _sql(comp, "UPDATE chunks SET origin = ? WHERE id = 'c3'", ORIGIN_CONSOLIDATION_POLICY)
    _sql(comp, "UPDATE chunks SET origin = 'other' WHERE id = 'c2'")
    for source, kind in (("c0", "related"), ("c1", "consolidated_into"), ("c2", "related")):
        _sql(comp, "INSERT INTO chunk_relations VALUES (?, 'c3', ?, ?)", source, kind, now)
    for i in range(5):
        _sql(comp, "INSERT INTO sessions (id, started_at) VALUES (?, ?)", f"s{i}", now)
    for i in range(6):
        _sql(
            comp,
            "INSERT INTO schedules (id, cron_expr, job_kind, created_at) VALUES (?, 'x', 'y', ?)",
            f"j{i}",
            now,
        )
    for i in range(7):
        _sql(
            comp,
            "INSERT INTO memory_policies (id, name, policy_type, created_at, updated_at)"
            " VALUES (?, ?, 'p', ?, ?)",
            f"p{i}",
            f"p{i}",
            now,
            now,
        )


_SEEDED = [
    "chunks with access counts: 3",
    "chunks with use counts: 2",
    "chunks with importance scores: 1",
    "cross-reference edges: 3",
    "policy summaries: 1",
    "sessions: 5",
    "schedules: 6",
    "memory policies: 7",
]


async def test_each_kind_of_state_is_counted_in_its_own_unit(store, tmp_path):
    root, elsewhere = tmp_path / "memories", tmp_path / "elsewhere"
    root.mkdir()
    elsewhere.mkdir()
    comp = await store("live", [root, elsewhere])
    assert _state(comp, root) is None  # nothing recorded, nothing said
    await _seed_state(comp, root)
    # Store-wide, whichever directory the run is scoped to.
    for inspected in (root, elsewhere):
        path, finding = _state(comp, inspected)
        assert path == "(database)"
        assert finding.severity == "info"
        assert finding.items == [
            i + " (consolidated_into: 1, related: 2)" if i.startswith("cross") else i
            for i in _SEEDED
        ]
        assert ", ".join(_SEEDED) in finding.summary
        assert "not read" not in finding.summary


async def test_state_an_old_store_lacks_is_named_not_counted_as_zero(store, tmp_path):
    root = tmp_path / "memories"
    root.mkdir()
    comp = await store("live", [root])
    await _seed_state(comp, root)
    _sql(comp, "DROP TABLE schedules")
    _, finding = _state(comp, root)
    labels = [i.split(":")[0] for i in finding.items]
    assert labels == [label for label, _, _ in mod._DB_ONLY_STATE if label != "schedules"]
    assert finding.summary.endswith("(not read: schedules)")


async def test_the_counts_come_from_one_snapshot(store, tmp_path, monkeypatch):
    root = tmp_path / "memories"
    root.mkdir()
    comp = await store("live", [root])
    await _seed_state(comp, root)
    real = mod._open_readonly_db

    class WriterBetweenQueries:
        def __init__(self, conn):
            self.conn, self.close = conn, conn.close

        def execute(self, sql, *params):
            if "FROM sessions" in sql:
                _sql(comp, "DELETE FROM sessions")
            return self.conn.execute(sql, *params)

    monkeypatch.setattr(mod, "_open_readonly_db", lambda path: WriterBetweenQueries(real(path)))
    counts, _ = mod._read_db_only_state(comp.config.storage.sqlite_path)
    assert ("sessions", 5, "") in counts
    assert "sessions" not in [
        label for label, _, _ in mod._read_db_only_state(comp.config.storage.sqlite_path)[0]
    ]


async def test_the_reports_do_not_change_the_exit_code_or_status(store, tmp_path, monkeypatch):
    root = tmp_path / "memories"
    root.mkdir()
    (root / "n.md").write_text(_BODY, encoding="utf-8")
    comp = await store("live", [root])
    await comp.index_engine.index_path(root, namespace="held")
    _sql(comp, "UPDATE chunks SET access_count = 1")
    monkeypatch.setattr(mod, "_load_config_read_only", lambda: comp.config)

    as_json = CliRunner().invoke(cli, ["memory", "doctor", "--json"])
    payload = json.loads(as_json.stdout)
    assert (as_json.exit_code, payload["status"]) == (0, "ok")
    assert [f["check"] for d in payload["dirs"] for f in d["findings"]] == [
        "rebuild_namespace",
        "db_only_state",
    ]
    human = CliRunner().invoke(cli, ["memory", "doctor"])
    assert human.exit_code == 0
    assert "n.md: held -> default" in human.stdout
    assert "chunks with access counts: 1" in human.stdout


def test_a_missing_database_reports_only_that(tmp_path):
    config = Mem2MemConfig()
    config.storage.sqlite_path = tmp_path / "none.db"
    config.indexing.memory_dirs = []
    reports = mod._gather_reports(config=config, inspect_dirs=[])
    assert [f.check for r in reports for f in r.findings] == ["db_unavailable"]
    assert not (tmp_path / "none.db").exists()


def test_the_counts_are_read_without_writing(tmp_path):
    db_path = tmp_path / "bare.db"
    sqlite3.connect(db_path).close()
    counts, unread = mod._read_db_only_state(db_path)
    assert counts == []
    assert unread == [label for label, _, _ in mod._DB_ONLY_STATE]
    assert db_path.stat().st_size == 0


def test_the_guide_lists_the_same_working_state():
    guide = Path(__file__).resolve().parents[3] / "docs" / "guides" / "reference.md"
    text = " ".join(guide.read_text(encoding="utf-8").split())
    bullet = text.split("- **Working state.**", 1)[1].split("[Pinned Context]", 1)[0]
    listed = re.search(r"It counts (.+?)\.", bullet)
    assert listed is not None
    plain = re.sub(r" \([^)]*\)", "", listed.group(1)).replace(", and ", ", ")
    assert plain.split(", ") == [label for label, _, _ in mod._DB_ONLY_STATE]
