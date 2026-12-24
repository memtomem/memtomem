"""``mm memory doctor``: chunks a directory also stores under another source (#4411).

Rows are inserted with explicit ``content_hash`` values, so a pair is a copy
because its hashes match and not because its text happens to. Each group of
tests first shows a pair that *is* reported, so a case that expects nothing
cannot pass on a comparison that never ran.
"""

from __future__ import annotations

import itertools
import json
import re
import sqlite3
from pathlib import Path

import pytest
from click.testing import CliRunner

import memtomem.cli.memory_doctor_cmd as mod
from memtomem.cli import cli
from memtomem.config import Mem2MemConfig
from memtomem.models import CONSOLIDATED_SUFFIX, ORIGIN_CONSOLIDATION_POLICY
from memtomem.server.component_factory import close_components, create_components
from memtomem.storage.sqlite_helpers import norm_path, resolve_path
from test_memory_doctor import _insert_chunk

_STAMP = "2026-06-01T00:00:00"
_ids = itertools.count()

# ── Pure aggregation ────────────────────────────────────────────────


def _aggregate(groups: list[tuple[str, str, int]]) -> dict[str, mod._CopiedChunks]:
    """Owner = the first path segment; ``u…`` sources have none."""

    def owner_of(source: str) -> str | None:
        owner = source.split("/")[0]
        return None if owner.startswith("u") else owner

    return mod._copied_chunks_by_owner(groups, owner_of)


_WEIGHTED = [
    ("X", "A/a1", 2),
    ("U", "A/a1", 1),
    ("X", "A/a2", 1),
    ("Y", "A/a3", 1),
    ("X", "B/b1", 1),
    ("X", "B/b2", 1),
    ("Y", "B/b3", 1),
    ("Y", "C/c1", 1),
]


def test_rows_are_counted_once_per_partner_owner():
    by_owner = _aggregate(_WEIGHTED)
    summary = {
        owner: (entry.copies, entry.eligible, dict(entry.partners))
        for owner, entry in by_owner.items()
    }
    assert summary == {
        # a1's two X rows and a2's one have copies in A and in B; a3's Y in B and C.
        "A": (4, 5, {"A": 3, "B": 4, "C": 1}),
        "B": (3, 3, {"A": 3, "B": 2, "C": 1}),
        "C": (1, 1, {"A": 1, "B": 1}),
    }
    # A row with copies under two owners is in two items, so they are not a partition.
    assert sum(by_owner["A"].partners.values()) > by_owner["A"].copies


def test_the_finding_orders_items_by_count_then_text():
    by_owner = _aggregate(_WEIGHTED)
    labels = {"A": "/roots/a", "B": "/roots/b", "C": "/roots/c"}
    finding = mod._copied_chunks_finding(by_owner["A"], "A", labels)
    assert finding is not None
    assert (finding.check, finding.severity) == ("copied_chunks", "info")
    assert finding.summary.startswith("4 of 5 chunk(s) of 200+ characters ")
    assert finding.items == [
        "4 also under /roots/b",
        "3 also in another file of this directory",
        "1 also under /roots/c",
    ]
    # Equal counts go by the text shown, not by the order the partners were met in.
    tied = mod._copied_chunks_finding(by_owner["C"], "C", {"A": "/roots/z", "B": "/roots/b"})
    assert tied is not None
    assert list(by_owner["C"].partners) == ["A", "B"]
    assert tied.items == ["1 also under /roots/b", "1 also under /roots/z"]


def test_a_hash_repeated_in_one_source_counts_both_rows_and_no_local_partner():
    entry = _aggregate([("X", "A/a1", 2), ("X", "B/b1", 1)])["A"]
    assert (entry.copies, entry.eligible, dict(entry.partners)) == (2, 2, {"B": 2})


def test_two_unowned_sources_count_each_row_once():
    by_owner = _aggregate([("X", "A/a1", 1), ("X", "u/1", 1), ("X", "u/2", 1)])
    assert set(by_owner) == {"A"}  # an unowned source has no directory report
    entry = by_owner["A"]
    assert (entry.copies, dict(entry.partners)) == (1, {None: 1})
    finding = mod._copied_chunks_finding(entry, "A", {})
    assert finding is not None
    assert finding.items == ["1 also under no configured directory"]


def test_the_same_hash_twice_in_one_source_only_is_not_a_copy():
    by_owner = _aggregate([("X", "A/a1", 2)])
    assert (by_owner["A"].copies, by_owner["A"].eligible) == (0, 2)
    assert mod._copied_chunks_finding(by_owner["A"], "A", {}) is None


def test_a_hash_shared_by_many_sources_costs_its_owners_not_its_files(monkeypatch):
    owners, files = 20, 4000
    groups = [("X", f"o{n % owners:02d}/f{n}", 1) for n in range(files)]
    lookups = 0
    updates = 0

    def owner_of(source: str) -> str | None:
        nonlocal lookups
        lookups += 1
        return source.split("/")[0]

    class Counted(mod.Counter):
        def __setitem__(self, key, value):
            nonlocal updates
            updates += 1
            super().__setitem__(key, value)

    class Entry(mod._CopiedChunks):
        def __init__(self):
            super().__init__(partners=Counted())

    monkeypatch.setattr(mod, "_CopiedChunks", Entry)
    by_owner = mod._copied_chunks_by_owner(groups, owner_of)
    per_owner = files // owners
    assert {
        owner: (entry.copies, entry.eligible, set(entry.partners.values()), len(entry.partners))
        for owner, entry in by_owner.items()
    } == {f"o{n:02d}": (per_owner, per_owner, {per_owner}, owners) for n in range(owners)}
    assert lookups <= 2 * files
    # One update per owner and partner; going file by file would be files × owners.
    assert updates == owners * owners


def test_only_the_wanted_owners_get_a_result_and_partners_stay_store_wide():
    by_owner = mod._copied_chunks_by_owner(_WEIGHTED, lambda s: s.split("/")[0], {"C"})
    assert {k: (v.copies, v.eligible, dict(v.partners)) for k, v in by_owner.items()} == {
        "C": (1, 1, {"A": 1, "B": 1})
    }


# ── Reader and wiring ───────────────────────────────────────────────


@pytest.fixture
async def store(tmp_path, monkeypatch):
    """``await store(dirs)`` opens a real BM25-only stack over ``dirs``."""
    from helpers import isolate_memtomem_env

    isolate_memtomem_env(monkeypatch)
    opened = []

    async def open_(dirs: list[Path], **indexing):
        for d in dirs:
            d.mkdir(parents=True, exist_ok=True)
        config = Mem2MemConfig()
        config.storage.sqlite_path = tmp_path / "live.db"
        config.indexing.memory_dirs = dirs
        config.embedding.dimension = 1024
        config.search.enable_dense = False
        for key, value in indexing.items():
            setattr(config.indexing, key, value)
        comp = await create_components(config, load_ambient_config=False)
        opened.append(comp)
        return comp

    yield open_
    for comp in opened:
        await close_components(comp)


def _add(
    comp,
    source: Path,
    content_hash: str,
    *,
    line: int = 0,
    chars: int = 200,
    content: str | None = None,
) -> str:
    """Insert one row; returns the stored ``source_file`` key."""
    _insert_chunk(
        comp.storage,
        chunk_id=f"row-{next(_ids)}",
        source_file=source,
        content="x" * chars if content is None else content,
        content_hash=content_hash,
        start_line=line,
    )
    return norm_path(source)


def _sql(comp, sql: str, *params: object) -> None:
    db = comp.storage._get_db()
    db.execute(sql, params)
    db.commit()


def _rows(comp) -> int:
    return comp.storage._get_db().execute("SELECT COUNT(*) FROM chunks").fetchone()[0]


def _label(root: Path) -> str:
    return str(resolve_path(root))


def _parse(finding) -> tuple[int, int, dict[str, int]]:
    """``(n, m, {item text after "also ": count})`` of one finding."""
    head = re.match(r"(\d+) of (\d+) chunk\(s\) of 200\+ characters ", finding.summary)
    assert head, finding.summary
    items: dict[str, int] = {}
    for item in finding.items:
        count, where = re.fullmatch(r"(\d+) also (.+)", item).groups()
        assert where not in items
        items[where] = int(count)
    return int(head[1]), int(head[2]), items


def _copied(comp, inspect: list[Path]) -> dict[str, tuple[int, int, dict[str, int]]]:
    """``{directory: (n, m, items)}`` for every report that carries the finding."""
    out: dict[str, tuple[int, int, dict[str, int]]] = {}
    for report in mod._gather_reports(config=comp.config, inspect_dirs=inspect):
        for finding in report.findings:
            if finding.check == "copied_chunks":
                assert report.path not in out
                out[report.path] = _parse(finding)
    return out


def _other_checks(comp, inspect: list[Path]) -> list[tuple[str, str]]:
    return [
        (report.path, finding.check)
        for report in mod._gather_reports(config=comp.config, inspect_dirs=inspect)
        for finding in report.findings
        if finding.check != "copied_chunks"
    ]


async def test_no_shared_hash_reports_nothing_and_a_shared_one_is_reported(store, tmp_path):
    a, b = tmp_path / "a", tmp_path / "b"
    comp = await store([a, b])
    _add(comp, a / "n.md", "X")
    _add(comp, b / "n.md", "Y")
    assert _rows(comp) == 2
    assert _copied(comp, [a, b]) == {}

    _add(comp, b / "m.md", "X")
    assert _copied(comp, [a, b]) == {
        _label(a): (1, 1, {f"under {_label(b)}": 1}),
        _label(b): (1, 2, {f"under {_label(a)}": 1}),
    }


async def test_the_weighted_fixture_through_the_reader(store, tmp_path):
    a, b, c = tmp_path / "A", tmp_path / "B", tmp_path / "C"
    comp = await store([a, b, c])
    line = itertools.count()
    for content_hash, source, rows in _WEIGHTED:
        root, name = source.split("/")
        for _ in range(rows):
            _add(comp, tmp_path / root / f"{name}.md", content_hash, line=next(line))
    assert _rows(comp) == sum(rows for _, _, rows in _WEIGHTED)
    la, lb, lc = _label(a), _label(b), _label(c)
    assert _copied(comp, [a, b, c]) == {
        la: (4, 5, {f"under {lb}": 4, "in another file of this directory": 3, f"under {lc}": 1}),
        lb: (3, 3, {f"under {la}": 3, "in another file of this directory": 2, f"under {lc}": 1}),
        lc: (1, 1, {f"under {la}": 1, f"under {lb}": 1}),
    }


async def test_199_characters_are_not_compared_and_200_are(store, tmp_path):
    a, b, c = tmp_path / "a", tmp_path / "b", tmp_path / "c"
    comp = await store([a, b, c])
    # The short pair is in a and b, the long one in a and c.
    _add(comp, a / "short.md", "S", chars=199)
    _add(comp, b / "short.md", "S", chars=199)
    _add(comp, a / "long.md", "L", chars=200)
    _add(comp, c / "long.md", "L", chars=200)
    assert _rows(comp) == 4
    assert _copied(comp, [a, b, c]) == {
        _label(a): (1, 1, {f"under {_label(c)}": 1}),
        _label(c): (1, 1, {f"under {_label(a)}": 1}),
    }


@pytest.mark.parametrize(
    "unit",
    [pytest.param("x\0", id="embedded-nul"), pytest.param("\ud55c", id="multibyte")],
)
async def test_the_threshold_counts_characters_whatever_they_are(store, tmp_path, unit):
    a, b, c = tmp_path / "a", tmp_path / "b", tmp_path / "c"
    comp = await store([a, b, c])
    text = unit * 200
    for root, name, content_hash, chars in (
        (a, "short.md", "S", 199),
        (b, "short.md", "S", 199),
        (a, "long.md", "L", 200),
        (c, "long.md", "L", 200),
    ):
        _add(comp, root / name, content_hash, content=text[:chars])
    stored = comp.storage._get_db().execute("SELECT content FROM chunks").fetchall()
    assert sorted(len(row[0]) for row in stored) == [199, 199, 200, 200]
    assert _copied(comp, [a, b, c]) == {
        _label(a): (1, 1, {f"under {_label(c)}": 1}),
        _label(c): (1, 1, {f"under {_label(a)}": 1}),
    }


async def test_a_source_with_many_hashes_is_resolved_once(store, tmp_path, monkeypatch):
    import memtomem.indexing.engine as engine_mod

    a, b = tmp_path / "a", tmp_path / "b"
    comp = await store([a, b])
    hashes = 5
    for root in (a, b):
        for n in range(hashes):
            _add(comp, root / "n.md", f"H{n}", line=n)

    calls: list[tuple[str, object]] = []
    real = engine_mod.resolve_owning_memory_dir

    def spy(source, memory_dirs, *, root_prefixes=None):
        calls.append((str(source), root_prefixes))
        return real(source, memory_dirs, root_prefixes=root_prefixes)

    monkeypatch.setattr(engine_mod, "resolve_owning_memory_dir", spy)
    signals = len(mod._read_source_signals(comp.config.storage.sqlite_path))
    assert signals == 2
    assert _copied(comp, [a, b]) == {
        _label(a): (hashes, hashes, {f"under {_label(b)}": hashes}),
        _label(b): (hashes, hashes, {f"under {_label(a)}": hashes}),
    }
    # The report's own lookup takes no prefixes and runs once per signal row.
    # The comparison adds one per source, all on the prefixes computed once.
    with_prefixes = [(source, prefixes) for source, prefixes in calls if prefixes is not None]
    assert sorted(source for source, _ in with_prefixes) == sorted(
        [norm_path(a / "n.md"), norm_path(b / "n.md")]
    )
    assert len({id(prefixes) for _, prefixes in with_prefixes}) == 1
    assert len(calls) == signals + len(with_prefixes)


@pytest.mark.parametrize("hidden", ["held", "pending"])
async def test_a_hidden_source_is_not_counted_and_the_visible_pair_still_is(
    store, tmp_path, hidden
):
    a, b, c = tmp_path / "a", tmp_path / "b", tmp_path / "c"
    comp = await store([a, b, c])
    _add(comp, a / "n.md", "X")
    key = _add(comp, b / "hidden.md", "X")
    _add(comp, b / "kept.md", "X")
    _add(comp, b / "other.md", "Z")
    _add(comp, c / "n.md", "X")
    la, lb, lc = _label(a), _label(b), _label(c)
    assert _copied(comp, [a, b, c])[lb] == (
        2,
        3,
        {f"under {la}": 2, "in another file of this directory": 2, f"under {lc}": 2},
    )

    if hidden == "held":
        _sql(comp, "INSERT INTO held_sources VALUES (?, ?, ?, ?)", key, _STAMP, _STAMP, "missing")
    else:
        _sql(comp, "INSERT INTO pending_source_checks VALUES (?, ?)", key, _STAMP)
    assert _copied(comp, [a, b, c]) == {
        la: (1, 1, {f"under {lb}": 1, f"under {lc}": 1}),
        lb: (1, 2, {f"under {la}": 1, f"under {lc}": 1}),
        lc: (1, 1, {f"under {la}": 1, f"under {lb}": 1}),
    }


async def test_policy_summaries_are_not_compared(store, tmp_path):
    a, b = tmp_path / "a", tmp_path / "b"
    comp = await store([a, b])
    _add(comp, a / "n.md", "X")
    parent = _add(comp, b / "parent.md", "P")
    with_parent = _add(comp, b / "p1.md", "X")
    orphan = _add(comp, b / "p2.md", "X", line=1)
    assert _copied(comp, [a, b])[_label(a)] == (1, 1, {f"under {_label(b)}": 1})

    # Summaries are keyed by their parent's path plus the suffix; one has a
    # parent row, the other's parent holds nothing.
    for key, new in ((with_parent, parent), (orphan, norm_path(b / "gone.md"))):
        _sql(
            comp,
            "UPDATE chunks SET origin = ?, source_file = ? WHERE source_file = ?",
            ORIGIN_CONSOLIDATION_POLICY,
            new + CONSOLIDATED_SUFFIX,
            key,
        )
    origins = comp.storage._get_db().execute("SELECT origin FROM chunks ORDER BY origin").fetchall()
    assert [row[0] for row in origins] == [None, None, *[ORIGIN_CONSOLIDATION_POLICY] * 2]
    assert _copied(comp, [a, b]) == {}

    _add(comp, b / "plain.md", "X")  # ``origin`` NULL is compared
    assert _copied(comp, [a, b])[_label(a)] == (1, 1, {f"under {_label(b)}": 1})


async def test_two_stored_spellings_of_one_file_are_two_sources(store, tmp_path):
    a = tmp_path / "a"
    comp = await store([a])
    canonical = _add(comp, a / "n.md", "X")
    other = _add(comp, a / "tmp.md", "X", line=1)
    alias = str(Path(canonical).parent) + "/./n.md"
    _sql(comp, "UPDATE chunks SET source_file = ? WHERE source_file = ?", alias, other)
    assert norm_path(Path(alias)) == canonical  # one file, one owner
    assert _copied(comp, [a]) == {_label(a): (2, 2, {"in another file of this directory": 2})}

    # The hold names one stored spelling, so only that one drops out.
    _sql(comp, "INSERT INTO held_sources VALUES (?, ?, ?, ?)", alias, _STAMP, _STAMP, "missing")
    assert mod._read_copy_groups(comp.config.storage.sqlite_path) == [("X", canonical, 1)]
    assert _copied(comp, [a]) == {}


async def test_a_child_root_is_a_partner_when_only_the_parent_is_inspected(store, tmp_path):
    parent = tmp_path / "notes"
    child = parent / "child"
    comp = await store([parent, child])
    _add(comp, parent / "p.md", "X")
    _add(comp, child / "c.md", "X")
    _add(comp, child / "d.md", "D")
    assert _rows(comp) == 3
    reports = mod._gather_reports(config=comp.config, inspect_dirs=[parent])
    assert [r.path for r in reports if not r.path.startswith("(")] == [_label(parent)]
    # ``c.md`` and ``d.md`` belong to the child: not in the parent's total, and
    # the copy is under the child, not "another file of this directory".
    assert _copied(comp, [parent]) == {_label(parent): (1, 1, {f"under {_label(child)}": 1})}


async def test_more_partners_than_the_sample_limit(store, tmp_path, monkeypatch):
    """Real files, really indexed, so the run is clean apart from the finding."""
    roots = [tmp_path / f"r{i:02d}" for i in range(10)]
    comp = await store(roots)
    body = "# Note\n\n" + "The deploy pipeline uses blue-green with a five minute bake. " * 5 + "\n"
    for root in roots:
        (root / "note.md").write_text(body, encoding="utf-8")
        await comp.index_engine.index_path(root)
    monkeypatch.setattr(mod, "_load_config_read_only", lambda: comp.config)

    as_json = CliRunner().invoke(cli, ["memory", "doctor", "--json"])
    payload = json.loads(as_json.stdout)
    assert (as_json.exit_code, payload["status"]) == (0, "ok")
    found = [
        (d["path"], f)
        for d in payload["dirs"]
        for f in d["findings"]
        if f["check"] == "copied_chunks"
    ]
    assert sorted(path for path, _ in found) == sorted(_label(root) for root in roots)
    for path, finding in found:
        assert finding["severity"] == "info"
        assert finding["count"] == len(finding["items"]) == 9
        assert sorted(finding["items"]) == sorted(
            f"1 also under {_label(root)}" for root in roots if _label(root) != path
        )

    human = CliRunner().invoke(cli, ["memory", "doctor"])
    assert human.exit_code == 0
    blocks = human.stdout.split("\n■ ")[1:]
    assert len(blocks) == 10
    for block in blocks:
        assert len(re.findall(r"^      - 1 also under ", block, flags=re.M)) == 8
        assert block.count("… and 1 more") == 1


def _bare_store(db_path: Path, *, signal_columns: bool) -> None:
    """A hand-built store the copy statement can read, with or without the signal columns."""
    extra = ", access_count INTEGER, last_accessed_at TEXT, importance_score REAL"
    conn = sqlite3.connect(db_path)
    conn.execute(
        "CREATE TABLE chunks(id TEXT, content TEXT, content_hash TEXT, source_file TEXT,"
        f" origin TEXT{extra if signal_columns else ''})"
    )
    conn.execute("CREATE TABLE held_sources(source_file TEXT PRIMARY KEY)")
    conn.execute("CREATE TABLE pending_source_checks(source_file TEXT PRIMARY KEY)")
    conn.commit()
    conn.close()


def _bare_pair(db_path: Path, a: Path, b: Path) -> None:
    conn = sqlite3.connect(db_path)
    for n, root in enumerate((a, b)):
        conn.execute(
            "INSERT INTO chunks(id, content, content_hash, source_file) VALUES (?, ?, 'X', ?)",
            (f"row-{n}", "x" * 200, norm_path(root / "n.md")),
        )
    conn.commit()
    conn.close()


def _spy_reader(monkeypatch) -> list[Path]:
    calls: list[Path] = []
    real = mod._read_copy_groups

    def spy(db_path: Path):
        calls.append(db_path)
        return real(db_path)

    monkeypatch.setattr(mod, "_read_copy_groups", spy)
    return calls


def test_unreadable_signals_mean_the_comparison_is_not_made(tmp_path, monkeypatch):
    from helpers import isolate_memtomem_env

    isolate_memtomem_env(monkeypatch)
    a, b = tmp_path / "a", tmp_path / "b"
    a.mkdir()
    b.mkdir()
    db_path = tmp_path / "old.db"
    _bare_store(db_path, signal_columns=False)
    _bare_pair(db_path, a, b)
    # The copy statement alone would find the pair on this store.
    assert sorted(mod._read_copy_groups(db_path)) == [
        ("X", norm_path(a / "n.md"), 1),
        ("X", norm_path(b / "n.md"), 1),
    ]
    assert mod._read_source_signals(db_path) is None

    config = Mem2MemConfig()
    config.storage.sqlite_path = db_path
    config.indexing.memory_dirs = [a, b]
    calls = _spy_reader(monkeypatch)
    reports = mod._gather_reports(config=config, inspect_dirs=[a, b])
    checks = [f.check for r in reports for f in r.findings]
    assert "db_unavailable" in checks
    assert "copied_chunks" not in checks
    assert calls == []


async def test_no_configured_directory_does_not_read_the_store(store, tmp_path, monkeypatch):
    a, b = tmp_path / "a", tmp_path / "b"
    comp = await store([a, b])
    _add(comp, a / "n.md", "X")
    _add(comp, b / "n.md", "X")
    assert set(_copied(comp, [a, b])) == {_label(a), _label(b)}

    comp.config.indexing.memory_dirs = []
    monkeypatch.setattr(mod, "_load_config_read_only", lambda: comp.config)
    calls = _spy_reader(monkeypatch)
    result = CliRunner().invoke(cli, ["memory", "doctor", "--json"])
    payload = json.loads(result.stdout)
    assert calls == []
    # The store-wide notes are still reported: both sources are now unowned.
    assert [(d["path"], f["check"]) for d in payload["dirs"] for f in d["findings"]] == [
        ("(unowned)", "unowned_chunks")
    ]


async def test_a_store_without_the_hold_tables_gets_no_finding(store, tmp_path):
    a, b = tmp_path / "a", tmp_path / "b"
    comp = await store([a, b])
    _add(comp, a / "n.md", "X")
    _add(comp, b / "n.md", "X")
    assert set(_copied(comp, [a, b])) == {_label(a), _label(b)}
    before = _other_checks(comp, [a, b])

    _sql(comp, "DROP TABLE pending_source_checks")
    assert mod._read_copy_groups(comp.config.storage.sqlite_path) is None
    assert _copied(comp, [a, b]) == {}
    assert _other_checks(comp, [a, b]) == before


def test_a_store_that_disappears_after_the_signals_gets_no_finding(tmp_path, monkeypatch):
    from helpers import isolate_memtomem_env

    isolate_memtomem_env(monkeypatch)
    a, b = tmp_path / "a", tmp_path / "b"
    a.mkdir()
    b.mkdir()
    db_path = tmp_path / "bare.db"
    _bare_store(db_path, signal_columns=True)
    _bare_pair(db_path, a, b)
    config = Mem2MemConfig()
    config.storage.sqlite_path = db_path
    config.indexing.memory_dirs = [a, b]

    def findings() -> list[tuple[str, mod.Finding]]:
        return [
            (r.path, f)
            for r in mod._gather_reports(config=config, inspect_dirs=[a, b])
            for f in r.findings
        ]

    present = findings()
    assert [path for path, f in present if f.check == "copied_chunks"] == [_label(a), _label(b)]

    real = mod._read_source_signals

    def signals_then_gone(path: Path):
        rows = real(path)
        db_path.unlink()
        return rows

    monkeypatch.setattr(mod, "_read_source_signals", signals_then_gone)
    gone = findings()
    assert not db_path.exists()  # not created again by a later reader
    # ``db_only_state`` reads the store later, so it names more it could not read.
    unread = {
        name: [f.summary.split("(not read: ")[1] for _, f in found if f.check == "db_only_state"]
        for name, found in (("present", present), ("gone", gone))
    }
    assert [len(notes) for notes in unread.values()] == [1, 1]
    assert "chunks with access counts" not in unread["present"][0]
    assert "chunks with access counts" in unread["gone"][0]
    # Everything else the report said is still said, word for word.
    changed = ("copied_chunks", "db_only_state")
    assert [(path, f) for path, f in gone if f.check != "db_only_state"] == [
        (path, f) for path, f in present if f.check not in changed
    ]


def test_a_missing_database_is_not_created(tmp_path):
    db_path = tmp_path / "none.db"
    assert mod._read_copy_groups(db_path) is None
    assert not db_path.exists()


@pytest.mark.parametrize("fails", [False, True])
def test_the_reader_is_read_only_and_closes_its_connection(tmp_path, monkeypatch, fails):
    db_path = tmp_path / "bare.db"
    _bare_store(db_path, signal_columns=True)
    _bare_pair(db_path, tmp_path / "a", tmp_path / "b")
    if fails:
        conn = sqlite3.connect(db_path)
        conn.execute("DROP TABLE held_sources")
        conn.commit()
        conn.close()

    opened: list[tuple[str, sqlite3.Connection]] = []
    real_connect = sqlite3.connect

    def spy_connect(database, *args, **kwargs):
        conn = real_connect(database, *args, **kwargs)
        opened.append((database, conn))
        return conn

    before = db_path.read_bytes()
    with monkeypatch.context() as patch:
        patch.setattr(mod.sqlite3, "connect", spy_connect)
        groups = mod._read_copy_groups(db_path)

    assert (groups is None) is fails
    if not fails:
        assert len(groups) == 2
    ((uri, conn),) = opened
    assert uri.startswith("file:") and uri.endswith("?mode=ro")
    with pytest.raises(sqlite3.ProgrammingError):  # closed on both paths
        conn.execute("SELECT 1")
    assert db_path.read_bytes() == before

    # ``query_only`` is on for the connection the statement runs on.
    seen: list[int] = []
    real_open = mod._open_readonly_db

    def spy_open(path: Path):
        conn = real_open(path)
        seen.append(conn.execute("PRAGMA query_only").fetchone()[0])
        return conn

    monkeypatch.setattr(mod, "_open_readonly_db", spy_open)
    mod._read_copy_groups(db_path)
    assert seen == [1]


# ── The remedy the docs row points at ───────────────────────────────

_DOCS = Path(__file__).resolve().parents[3] / "docs" / "guides"


async def test_the_documented_pattern_excludes_the_matching_directories_and_keeps_siblings(
    store, tmp_path
):
    """``configuration.md`` says a pattern is matched against the absolute path too."""
    section = (_DOCS / "configuration.md").read_text(encoding="utf-8")
    section = section.split("### Exclude patterns", 1)[1].split("\n### ", 1)[0]
    (pattern,) = set(re.findall(r"`(\*\*/\.claude/projects/-Users-olduser-\*/\*\*)`", section))

    projects = tmp_path / ".claude" / "projects"
    old = projects / "-Users-olduser-app" / "memory"
    old_too = projects / "-Users-olduser-site" / "memory"
    kept = projects / "-Users-me-app" / "memory"
    comp = await store([old, old_too, kept], exclude_patterns=[pattern])
    for root in (old, old_too, kept):
        (root / "note.md").write_text("# n\n", encoding="utf-8")
    # The same root-relative name under every root: only the absolute path differs.
    assert comp.index_engine.is_excluded(old / "note.md")
    assert comp.index_engine.is_excluded(old_too / "note.md")
    assert not comp.index_engine.is_excluded(kept / "note.md")

    row = (_DOCS / "reference" / "organization-maintenance.md").read_text(encoding="utf-8")
    (line,) = [text for text in row.splitlines() if text.startswith("| `copied_chunks` |")]
    assert "configuration.md#exclude-patterns" in line
