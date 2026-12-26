"""``memtomem.backfill.writer``: memories to Markdown and index, and one run back out again."""

from __future__ import annotations

import json
import time
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

from memtomem.backfill import writer
from memtomem.backfill.model import CodeProof, Memory, RunReport
from memtomem.chunking.markdown import MarkdownChunker
from memtomem.tools.code_refs import extract_citations

HEAD = "5efeb2870a1b" + "0" * 28
SECRET = "ghp_" + "A1b2C3d4E5f6G7h8I9j0" + "K1L2M3N4O5P6Q7R8"


def memory(n: int = 1, **changes: Any) -> Memory:
    base = Memory(
        id=f"{n:012x}",
        title=f"Fact number {n}",
        statement=f"The loader number {n} reads its settings before it opens the store.",
        why="Opening first would migrate a store nobody asked for.",
        kind="decision",
        sources=(f"commit:{n:012x}",),
        quote="reads its settings before it opens the store",
        date="2026-05-01",
        paths=("src/loader.py",),
        proof=CodeProof("src/loader.py", 12, "settings = read()"),
        search_terms=("startup order",),
    )
    return replace(base, **changes)


@pytest.fixture
def comp(bm25_only_components, tmp_path: Path):
    components, _ = bm25_only_components
    root = tmp_path / "proj"
    tier = root / ".memtomem" / "memories.local"
    tier.mkdir(parents=True)
    components.config.indexing.project_memory_dirs = [tier]
    return components


@pytest.fixture
def root(comp, tmp_path: Path) -> Path:
    return tmp_path / "proj"


async def write(comp, root: Path, *memories: Memory, refs: tuple[str, ...] = ()):
    done = refs or tuple(r for m in memories for r in m.sources)
    return await writer.write_memories(comp, root, memories, RunReport(head=HEAD), done)


def directory(root: Path) -> Path:
    return root / ".memtomem" / "memories.local" / "backfill"


async def chunks(comp, path: Path):
    return await comp.storage.list_chunks_by_source(path)


def edit(path: Path, old: str, new: str) -> None:
    text = path.read_text(encoding="utf-8")
    assert old in text
    path.write_text(text.replace(old, new), encoding="utf-8")


# ── The section ───────────────────────────────────────────────────────


async def test_a_memory_is_one_section_and_one_chunk(comp, root: Path) -> None:
    record = await write(comp, root, memory(1), memory(2), memory(3))

    path = directory(root) / "src.md"
    stored = await chunks(comp, path)
    assert record.outcome == {"added": 3} and record.errors == []
    assert len(stored) == 3
    first = next(c for c in stored if "number 1 " in c.content)
    assert set(first.metadata.tags) == {"backfill", "decision", f"git-head-{HEAD}"}
    assert first.metadata.scope == "project_local"
    assert "000000000001" in path.read_text(encoding="utf-8")
    assert "> backfill" not in first.content and "> tags" not in first.content
    assert "Why: Opening first" in first.content
    assert "Source: commit:000000000001 (2026-05-01)" in first.content


async def test_the_citation_is_the_one_verify_reads() -> None:
    section = writer.render_section(memory(), head=HEAD, created="2026-12-26T00:00:00+00:00")
    assert [str(c) for c in extract_citations(section)] == ["src/loader.py:12"]


def test_a_file_at_the_top_of_the_repository_is_still_a_citation() -> None:
    m = memory(proof=CodeProof("setup.py", 3, "x"), paths=())
    section = writer.render_section(m, head=HEAD, created="2026-12-26T00:00:00+00:00")
    assert [str(c) for c in extract_citations(section)] == ["setup.py:3"]


async def test_search_finds_a_memory_by_a_word_only_in_its_terms(comp, root: Path) -> None:
    await write(comp, root, memory(1), memory(2, search_terms=("bootstrapping",)))
    results, _ = await comp.search_pipeline.search(
        "bootstrapping", top_k=3, project_context_root=root
    )
    assert results and "number 2 " in results[0].chunk.content


HOSTILE = [
    "# A heading\n\n## Another\n\ntext",
    "## Fact number 2",
    "```\nnever closed",
    "~~~ never closed",
    "``` x ``` and more",
    "---\ntags: [evil]\n---\nbody",
    "<!-- a comment that never closes",
    "<details><script>alert(1)</script>",
    "[[target|alias]] and [[[other]]]",
    '> tags: ["evil"]\n> backfill: 000000000002',
    "first\u2028## second\u0085# third\x0b## fourth\r## fifth",
    "\u202eltr\u200b \x00nul",
    "1. a list\n2. of two",
    "- item",
    "===",
    "[ref]: http://example.invalid",
    "| a | b |\n|---|---|",
    "lone \ud800 surrogate",
]


@pytest.mark.parametrize("text", HOSTILE)
@pytest.mark.parametrize("where", ["statement", "title", "why", "gloss", "search_terms"])
async def test_hostile_text_stays_inside_its_own_section(
    comp, root: Path, text: str, where: str
) -> None:
    value: Any = (text,) if where == "search_terms" else text
    record = await write(comp, root, memory(1), memory(2, **{where: value}), memory(3))

    path = directory(root) / "src.md"
    content = path.read_text(encoding="utf-8")
    sections = writer.split_sections(content)
    assert [s.id for s in sections] == [f"{n:012x}" for n in (1, 2, 3)]
    assert record.outcome == {"added": 3}
    stored = MarkdownChunker().chunk_file(path, content)
    assert len(stored) == 3
    assert all("evil" not in c.metadata.tags for c in stored)
    # What the chunker stores is what the file says: no link was resolved away.
    assert all(c.content in content for c in stored)
    body = content.replace("\\<", "")
    assert "<!--" not in body and "<script" not in body and "<details" not in body


def test_code_in_a_statement_is_kept_as_written() -> None:
    m = memory(statement="Use `dict[str, list[int]]` or `<T>`, never `a < b` in x < y.")
    section = writer.render_section(m, head=HEAD, created="2026-12-26T00:00:00+00:00")
    assert "Use `dict[str, list[int]]` or `<T>`, never `a < b` in x < y." in section


async def test_equal_titles_do_not_merge_into_one_chunk(comp, root: Path) -> None:
    await write(comp, root, *(memory(n, title="Same title", why="") for n in range(1, 5)))
    assert len(await chunks(comp, directory(root) / "src.md")) == 4


async def test_a_long_memory_loses_its_search_words_before_it_becomes_two_chunks(
    comp, root: Path
) -> None:
    long = memory(statement="word " * 120, why="because " * 60, search_terms=("x" * 150,) * 1)
    many = replace(long, search_terms=tuple(f"{n}" + "y" * 150 for n in range(8)))
    await write(comp, root, many)
    assert len(await chunks(comp, directory(root) / "src.md")) == 1


async def test_what_cannot_be_stored_is_counted_and_left_out(comp, root: Path) -> None:
    record = await write(
        comp,
        root,
        memory(1),
        memory(2, statement=f"The token is {SECRET} and it works."),
        memory(3, why=f"Because {SECRET}."),
        memory(4, title=f"{SECRET}"),
        memory(5, search_terms=(SECRET,)),
        memory(6, statement=" \u200b "),
        memory(7, sources=("a rumour",)),
        memory(8, proof=CodeProof("../out.py", 1, "")),
        memory(9, statement="long " * 2_000),
        memory(10, gloss=f"토큰은 {SECRET} 이다."),
    )
    assert record.outcome == {
        "added": 1,
        "secret": 5,
        "empty": 1,
        "no_source": 1,
        "no_proof": 1,
        "too_long": 1,
    }
    everything = "".join(p.read_text() for p in (root / ".memtomem").rglob("*") if p.is_file())
    assert SECRET not in everything


@pytest.mark.parametrize("path", ["/etc/passwd", "../out.py", "a`b.py", "~/x.py", "a\nb.py"])
async def test_a_path_outside_the_repository_is_not_cited(comp, root: Path, path: str) -> None:
    record = await write(
        comp, root, memory(1, proof=CodeProof(path, 1, "")), memory(2, paths=(path,))
    )
    assert record.outcome == {"no_proof": 1, "added": 1}
    assert "Files:" not in (directory(root) / "src.md").read_text(encoding="utf-8")


async def test_the_gloss_follows_the_reason_in_the_same_chunk(comp, root: Path) -> None:
    gloss = "설정을 먼저 읽고 저장소를 연다."
    await write(comp, root, memory(1, gloss=gloss), memory(2))
    [first, second] = await chunks(comp, directory(root) / "src.md")
    parts = first.content.split("\n\n")
    assert [p.partition(":")[0] for p in parts[1:]] == ["Why", gloss, "Checked", "Source", "Also"]
    assert gloss not in second.content


async def test_a_gloss_too_long_for_one_chunk_is_left_out_last(comp, root: Path) -> None:
    long = memory(1, statement="word " * 200, why="because " * 60, gloss="긴 문장 " * 150)
    await write(comp, root, long)
    [chunk] = await chunks(comp, directory(root) / "src.md")
    assert "긴 문장" not in chunk.content and "Also:" not in chunk.content
    assert "Why:" in chunk.content and "Checked:" in chunk.content


# ── Files ─────────────────────────────────────────────────────────────


def _at(n: int, path: str) -> Memory:
    return memory(n, proof=CodeProof(path, 1, ""), paths=(path,))


def test_areas_follow_directories_only_as_deep_as_needed() -> None:
    few = [_at(1, "docs/a.md"), _at(2, "setup.py")]
    many = [_at(100 + n, f"packages/app/search/{n}.py") for n in range(40)]
    many += [_at(200 + n, f"packages/app/web/{n}.py") for n in range(40)]
    many += [_at(300, "packages/app/tiny/a.py"), _at(301, "other/a.py")]
    found = writer.Areas(filter(None, map(writer.subject_path, [*few, *many])))
    stems = [found.stem(m) for m in [*few, many[0], many[40], *many[-2:]]]
    assert stems == ["docs", "top-level", "packages-search", "packages-web", "packages", "other"]
    # A directory nobody expected goes with its nearest expected parent, or by its own name.
    assert found.stem(_at(1, "packages/app/new/deep/a.py")) == "packages"
    assert found.stem(_at(1, "unseen/deep/a.py")) == "unseen"


def test_a_memory_proved_by_a_test_is_filed_with_the_code_it_is_about() -> None:
    proved = memory(proof=CodeProof("tests/test_a.py", 1, ""), paths=("tests/x.py", "src/a.py"))
    assert writer.subject_path(proved) == "src/a.py"
    assert writer.subject_path(replace(proved, paths=())) == "tests/test_a.py"


async def test_files_stay_small_and_later_runs_fill_them_up(comp, root: Path) -> None:
    await write(comp, root, *(memory(n) for n in range(1, 41)))
    await write(comp, root, *(memory(n) for n in range(41, 51)))
    sizes = {
        p.name: len(writer.split_sections(p.read_text())) for p in directory(root).glob("*.md")
    }
    assert sizes == {"src.md": 30, "src-2.md": 20}


async def test_a_directory_whose_name_is_never_indexed_gets_another_file(comp, root: Path) -> None:
    record = await write(comp, root, _at(1, "credentials/store.py"), _at(2, "con/a.py"))
    assert set(record.files) == {"general.md", "con-files.md"}
    assert len(await chunks(comp, directory(root) / "general.md")) == 1


# ── Another run ───────────────────────────────────────────────────────


async def test_a_second_run_with_the_same_memories_changes_nothing(comp, root: Path) -> None:
    await write(comp, root, memory(1), memory(2))
    before = (directory(root) / "src.md").read_bytes()
    record = await write(comp, root, memory(1), memory(2))
    assert record.outcome == {"unchanged": 2} and record.memories == {}
    assert (directory(root) / "src.md").read_bytes() == before


async def test_a_changed_memory_replaces_its_section_and_undo_puts_it_back(
    comp, root: Path
) -> None:
    path = directory(root) / "src.md"
    first = await write(comp, root, memory(1), memory(2))
    original = path.read_text(encoding="utf-8")
    second = await write(comp, root, memory(1, statement="The loader now opens the store first."))
    assert second.outcome == {"replaced": 1}
    assert "now opens the store first" in path.read_text(encoding="utf-8")
    assert len(await chunks(comp, path)) == 2

    result = await writer.undo_run(comp, root, second.id)
    assert (result.restored, result.removed, result.kept) == (1, 0, [])
    assert path.read_text(encoding="utf-8") == original

    await writer.undo_run(comp, root, first.id)
    assert not path.exists()


async def test_undoing_the_older_run_first_does_not_bring_its_text_back(comp, root: Path) -> None:
    first = await write(comp, root, memory(1), memory(2))
    second = await write(comp, root, memory(1, statement="The loader now opens the store first."))
    result = await writer.undo_run(comp, root, first.id)
    assert (result.removed, result.replaced_later) == (1, 1)
    result = await writer.undo_run(comp, root, second.id)
    assert (result.removed, result.restored) == (1, 0)
    assert not (directory(root) / "src.md").exists()


async def test_an_edited_section_is_never_replaced(comp, root: Path) -> None:
    path = directory(root) / "src.md"
    await write(comp, root, memory(1), memory(2))
    edit(path, "The loader number 1 reads", "The loader number 1 (my note) reads")
    record = await write(comp, root, memory(1, statement="Something else entirely is true now."))
    assert record.outcome == {"kept_edited": 1}
    assert "(my note)" in path.read_text(encoding="utf-8")
    assert "Something else" not in path.read_text(encoding="utf-8")


async def test_a_section_the_person_deleted_is_not_written_again(comp, root: Path) -> None:
    path = directory(root) / "src.md"
    await write(comp, root, memory(1), memory(2))
    path.write_text(writer.split_sections(path.read_text())[1].text, encoding="utf-8")
    record = await write(comp, root, memory(1), memory(3))
    assert record.outcome == {"removed_by_hand": 1, "added": 1}
    assert "number 1 " not in path.read_text(encoding="utf-8")


async def test_known_refs_are_those_of_finished_runs_not_taken_back(comp, root: Path) -> None:
    assert writer.known_refs(root) == frozenset()
    first = await write(comp, root, memory(1), refs=("commit:a", "commit:b"))
    await write(comp, root, memory(2), refs=("commit:c",))
    assert writer.known_refs(root) == {"commit:a", "commit:b", "commit:c"}
    await writer.undo_run(comp, root, first.id)
    assert writer.known_refs(root) == {"commit:c"}


async def test_an_open_fence_left_in_a_file_does_not_swallow_new_memories(comp, root: Path) -> None:
    path = directory(root) / "src.md"
    await write(comp, root, memory(1))
    path.write_text(path.read_text() + "\n```\nmy open example\n", encoding="utf-8")
    record = await write(comp, root, memory(2))
    assert record.memories[f"{2:012x}"]["file"] == "src-2.md"


# ── Undo ──────────────────────────────────────────────────────────────


async def test_undo_removes_the_files_and_the_index_rows(comp, root: Path) -> None:
    record = await write(comp, root, memory(1), _at(2, "docs/a.md"))
    result = await writer.undo_run(comp, root, record.id)
    assert (result.removed, result.kept, result.errors) == (2, [], [])
    assert list(directory(root).glob("*.md")) == []
    assert await chunks(comp, directory(root) / "src.md") == []
    results, _ = await comp.search_pipeline.search(
        "loader settings store", top_k=5, project_context_root=root
    )
    assert results == []
    with pytest.raises(writer.BackfillWriteError, match="already undone"):
        await writer.undo_run(comp, root, record.id)


async def test_undo_keeps_what_the_person_edited_or_added(comp, root: Path) -> None:
    path = directory(root) / "src.md"
    record = await write(comp, root, memory(1), memory(2), memory(3))
    edit(path, "The loader number 2 reads", "The loader number 2 (mine) reads")
    path.write_text(path.read_text() + "\n## My own note\n\nKeep this.\n", encoding="utf-8")

    [(_, state)] = writer.run_states(root)
    assert (state.untouched, state.edited) == (2, ["src.md: Fact number 2"])
    result = await writer.undo_run(comp, root, record.id)

    assert result.removed == 2 and result.kept == ["src.md: Fact number 2"]
    left = path.read_text(encoding="utf-8")
    assert "(mine)" in left and "Keep this." in left and "number 1 " not in left
    assert len(await chunks(comp, path)) == 2


async def test_line_ends_and_blank_lines_are_not_an_edit(comp, root: Path) -> None:
    path = directory(root) / "src.md"
    record = await write(comp, root, memory(1), memory(2))
    path.write_bytes(path.read_bytes().replace(b"\n", b"\r\n") + b"\r\n\r\n")
    result = await writer.undo_run(comp, root, record.id)
    assert (result.removed, result.kept) == (2, [])


async def test_a_run_that_was_cut_off_can_be_undone(comp, root: Path, monkeypatch) -> None:
    real = writer._change_file
    calls = 0

    async def dies(*args: Any) -> list[str]:
        nonlocal calls
        calls += 1
        if calls == 2:
            raise KeyboardInterrupt
        return await real(*args)

    monkeypatch.setattr(writer, "_change_file", dies)
    with pytest.raises(KeyboardInterrupt):
        await write(comp, root, memory(1), _at(2, "docs/a.md"))
    monkeypatch.setattr(writer, "_change_file", real)

    [record] = writer.load_runs(root)
    assert record.status == "writing" and writer.known_refs(root) == frozenset()
    # Recorded but never written is not "deleted by hand".
    again = await write(comp, root, _at(2, "docs/a.md"))
    assert again.outcome == {"added": 1}
    await writer.undo_run(comp, root, again.id)
    result = await writer.undo_run(comp, root, record.id)
    assert result.removed == 1 and list(directory(root).glob("*.md")) == []


# ── Files somebody else holds ─────────────────────────────────────────


async def test_a_save_from_an_editor_in_between_wins(comp, root: Path, monkeypatch) -> None:
    path = directory(root) / "src.md"
    await write(comp, root, memory(1))
    from memtomem.context import _atomic

    real = _atomic.atomic_write_bytes

    def raced(target: Path, data: bytes, **kwargs: Any):
        if target == path:
            target.write_text("## Saved by an editor\n\nHello.\n", encoding="utf-8")
        return real(target, data, **kwargs)

    monkeypatch.setattr(_atomic, "atomic_write_bytes", raced)
    record = await write(comp, root, memory(2))
    assert record.outcome == {"added": 1} and record.errors == []
    assert list(record.files) == ["src-2.md"]
    assert path.read_text(encoding="utf-8").startswith("## Saved by an editor")


async def test_what_no_file_takes_is_read_again_next_time(comp, root: Path, monkeypatch) -> None:
    async def refuse(*args: Any) -> list[str]:
        raise writer._FileRefused("locked")

    monkeypatch.setattr(writer, "_change_file", refuse)
    record = await write(comp, root, memory(1), refs=(memory(1).sources[0], "commit:other"))
    assert record.outcome == {"not_written": 1} and record.errors == ["locked"]
    assert record.memories == {} and writer.known_refs(root) == {"commit:other"}


@pytest.mark.requires_symlinks
async def test_links_are_not_written_through(comp, root: Path, tmp_path: Path) -> None:
    outside = tmp_path / "outside.md"
    outside.write_text("## Theirs\n\nText.\n", encoding="utf-8")
    directory(root).mkdir()
    (directory(root) / "src.md").symlink_to(outside)
    record = await write(comp, root, memory(1))
    assert outside.read_text(encoding="utf-8") == "## Theirs\n\nText.\n"
    assert list(record.files) == ["src-2.md"]


async def test_an_unregistered_tier_is_refused(comp, root: Path) -> None:
    comp.config.indexing.project_memory_dirs = []
    with pytest.raises(writer.BackfillWriteError, match="mm mem init"):
        await write(comp, root, memory(1))


async def test_a_second_backfill_at_the_same_time_is_refused(root: Path) -> None:
    with writer.run_lock(root):
        with pytest.raises(writer.BackfillWriteError, match="another mm backfill"):
            with writer.run_lock(root):
                pass
    with writer.run_lock(root):
        pass


async def test_the_records_are_ignored_by_git_and_hold_no_statement(comp, root: Path) -> None:
    record = await write(comp, root, memory(1))
    state = root / ".memtomem" / "backfill"
    assert (state / ".gitignore").read_text() == "*\n"
    text = (state / "runs" / f"{record.id}.json").read_text(encoding="utf-8")
    assert json.loads(text)["status"] == "done"
    assert "reads its settings" not in text


async def test_an_unreadable_record_makes_its_sections_the_persons_own(comp, root: Path) -> None:
    record = await write(comp, root, memory(1))
    (root / writer.RUNS_REL / f"{record.id}.json").write_text("{", encoding="utf-8")
    again = await write(comp, root, memory(1, statement="Something else entirely is true now."))
    assert again.outcome == {"kept_edited": 1}


async def test_two_thousand_memories_take_seconds(comp, root: Path) -> None:
    many = [_at(n, f"packages/{'abcdefgh'[n % 8]}/{'xyz'[n % 3]}/{n}.py") for n in range(1, 2_001)]
    started = time.monotonic()
    record = await write(comp, root, *many)
    elapsed = time.monotonic() - started
    assert record.outcome == {"added": 2_000} and record.errors == []
    stored = sum([len(await chunks(comp, directory(root) / name)) for name in record.files])
    assert stored == 2_000
    print(f"2,000 memories in {elapsed:.1f}s, {len(record.files)} files")
    assert elapsed < 60


async def test_fifty_saves_cost_seconds_and_make_one_run(comp, root: Path) -> None:
    many = [_at(n, f"packages/{'abcdefgh'[n % 8]}/{'xyz'[n % 3]}/{n}.py") for n in range(1, 2_001)]
    paths = [f"packages/{'abcdefgh'[n % 8]}/{'xyz'[n % 3]}/a.py" for n in range(2_000)]
    run = writer.RunWriter(comp, root, HEAD, paths=paths)
    started = time.monotonic()
    for start in range(0, 2_000, 40):
        part = many[start : start + 40]
        await run.save(part, [r for m in part for r in m.sources])
        assert writer.known_refs(root) >= set(part[-1].sources)
    record = run.finish(RunReport(head=HEAD, kept=2_000))
    elapsed = time.monotonic() - started
    print(f"2,000 memories in 50 saves: {elapsed:.1f}s, {len(record.files)} files")
    assert elapsed < 60
    assert [r.id for r in writer.load_runs(root)] == [record.id]
    assert record.outcome == {"added": 2_000} and record.report["kept"] == 2_000
    assert "packages-a-x.md" in record.files
    result = await writer.undo_run(comp, root, record.id)
    assert result.removed == 2_000 and list(directory(root).glob("*.md")) == []


async def test_a_save_touches_only_the_files_it_adds_to(comp, root: Path) -> None:
    run = writer.RunWriter(comp, root, HEAD)
    await run.save([_at(1, "docs/a.md")], ["commit:a"])
    before = (directory(root) / "docs.md").stat()
    edit(directory(root) / "docs.md", "number 1 ", "number one ")
    await run.save([_at(2, "src/a.py")], ["commit:b"])
    record = run.finish(RunReport(head=HEAD), complete=False)
    assert (directory(root) / "docs.md").stat().st_ino == before.st_ino
    assert record.status == "stopped" and record.processed_refs == ["commit:a", "commit:b"]
    result = await writer.undo_run(comp, root, record.id)
    assert (result.removed, len(result.kept)) == (1, 1)
