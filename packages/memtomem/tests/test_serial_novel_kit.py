"""Pin the serial-novel continuity kit (examples/serial-novel/novel.py).

Unit tests run the kit in-process without memtomem. The retrieval tests index a
copy of the synthetic sample into a store private to that copy, through the real
``mm`` CLI with sockets blocked, and check results by chunk body, not by rank.
"""

from __future__ import annotations

import argparse
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import re
import shlex
import shutil
import sqlite3
import subprocess
import sys
import threading
import unicodedata

import pytest
import test_docs_guards as docs_guards

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="the kit uses fcntl (POSIX only)")

ROOT = Path(__file__).resolve().parents[3]
KIT_DIR = ROOT / "examples" / "serial-novel"
SAMPLE = KIT_DIR / "sample"
GATE = '{"wakeAgent": false}'

SANDBOX = """import os, socket
def denied(*args, **kwargs):
    raise RuntimeError('serial-novel test blocked socket access')
socket.socket.connect = denied
socket.socket.connect_ex = denied
socket.create_connection = denied
os.environ['_MEMTOMEM_TEST_RUNTIME_DIR'] = {runtime_dir!r}
os.environ['PYTEST_CURRENT_TEST'] = 'serial-novel kit child'
"""
RUN_CLI = "from memtomem.cli import cli\ncli()\n"


def mm_command(runtime_dir: Path | str | None = None) -> list[str]:
    """The test's `mm`: no network, and memtomem's runtime locks in the test's sandbox.

    `MM.env()` keeps only an allowlist, so the conftest's runtime-dir seam does not reach the
    child through the environment; the command carries it instead.
    """
    if runtime_dir is None:
        runtime_dir = os.environ["_MEMTOMEM_TEST_RUNTIME_DIR"]
    return [sys.executable, "-c", SANDBOX.format(runtime_dir=str(runtime_dir)) + RUN_CLI]


@pytest.fixture(scope="module")
def kit():
    spec = importlib.util.spec_from_file_location("serial_novel_kit", KIT_DIR / "novel.py")
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def no_mm(monkeypatch, tmp_path):
    monkeypatch.setenv("NOVEL_MM_COMMAND", json.dumps([str(tmp_path / "missing-mm")]))
    monkeypatch.setenv("NOVEL_REGISTRY", str(tmp_path / "registry.json"))


@pytest.fixture
def with_mm(monkeypatch, tmp_path):
    monkeypatch.setenv("NOVEL_MM_COMMAND", json.dumps(mm_command()))
    monkeypatch.setenv("NOVEL_REGISTRY", str(tmp_path / "registry.json"))


def copy_sample(dest: Path, slug: str = "misty", title: str = "물안개 등대") -> Path:
    shutil.copytree(SAMPLE, dest)
    toml = (dest / "novel.toml").read_text(encoding="utf-8")
    toml = toml.replace('slug = "misty"', f'slug = "{slug}"').replace(
        'title = "물안개 등대"', f'title = "{title}"'
    )
    toml += f'\n[index]\nmodel_cache = "{dest.parent / "models"}"\n'
    (dest / "novel.toml").write_text(toml, encoding="utf-8")
    return dest


@pytest.fixture
def novel_dir(tmp_path):
    return copy_sample(tmp_path / "misty")


def run(kit, *args):
    return kit.run([str(a) for a in args])


def ok(kit, *args):
    code, out, err = run(kit, *args)
    assert code == 0, err
    return out


def last_line(text: str) -> str:
    return [line for line in text.splitlines() if line.strip()][-1]


def make_writable(path: Path) -> None:
    os.chmod(path, 0o644)


def write_scenes(run_dir: Path, paragraphs: int = 14, title: str = "일곱 번째 계단") -> None:
    p1 = "서연은 새벽 첫 배가 떠나기 전에 등대 계단 앞에 섰다. 외투 안주머니의 은색 열쇠가 차갑게 손에 닿았다."
    p2 = "도윤은 붕대 감은 왼쪽 손목을 감싸 쥐고 계단 아래를 내려다보았다. 그는 위에서 기다리겠다고 했다."
    scene1 = ["## 장면 1 · 등대 계단, 새벽", *([p1, p2] * paragraphs)]
    scene2 = ["## 장면 2 · 일곱 번째 계단 아래, 새벽", *([p2, p1] * paragraphs)]
    (run_dir / "scene-1.md").write_text("\n\n".join(scene1) + "\n", encoding="utf-8")
    (run_dir / "scene-2.md").write_text("\n\n".join(scene2) + "\n", encoding="utf-8")
    (run_dir / "title.txt").write_text(title + "\n", encoding="utf-8")
    (run_dir / "notes.md").write_text("3줄 줄거리와 점검 메모\n", encoding="utf-8")


def run_dirs(novel: Path) -> list[Path]:
    work = novel / "drafts" / ".work"
    return sorted(p for p in work.iterdir() if re.fullmatch(r"\d{8}T\d{6}-[0-9a-f]{6}", p.name))


def draft_and_publish(kit, novel: Path) -> str:
    out = ok(kit, "--novel", novel, "next")
    assert out.startswith("MODE: DRAFT"), out[:200]
    run_dir = run_dirs(novel)[-1]
    write_scenes(run_dir)
    return ok(kit, "--novel", novel, "publish", "--run", run_dir.name)


def record_for(novel: Path, number: int, **body) -> dict:
    canon = next((novel / "canon").glob(f"ep-*{number}.md"))
    record = {
        "schema": 1,
        "episode": number,
        "source_sha256": hashlib.sha256(canon.read_bytes()).hexdigest(),
        "title": "일곱 번째 계단",
        "logline": "서연이 일곱 번째 계단을 연다.",
        "summary": "서연이 은색 열쇠로 일곱 번째 계단을 연다.",
        "cast": ["seoyeon"],
        "ending": "새벽, 계단 아래.",
    }
    record.update(body)
    return record


def expect_value(text: str) -> str:
    match = re.search(r"--expect (\S+)", text)
    assert match, text[:400]
    return match.group(1)


# ---------------------------------------------------------------------------
# Sample integrity and numbering
# ---------------------------------------------------------------------------


def test_sample_records_cover_every_canon_episode(kit, no_mm):
    result = kit.fold(kit.Novel(SAMPLE))
    assert (result.prefix_end, result.target, result.latest) == (8, None, 8)


def test_numbers_parse_any_width_and_sort_numerically(kit, tmp_path):
    folder = tmp_path / "numbers"
    folder.mkdir()
    for name in ("ep-999.md", "ep-1000.md", "ep-0002.md", "ep-1.md"):
        (folder / name).write_text("x", encoding="utf-8")
    novel = kit.Novel.__new__(kit.Novel)
    novel.root = tmp_path
    found = kit.Novel.numbered(novel, folder, kit.EPISODE_RE)
    assert sorted(found) == [1, 2, 999, 1000]
    assert found[1000].name == "ep-1000.md"


def test_duplicate_number_and_canon_gap_are_errors(kit, novel_dir, no_mm):
    shutil.copyfile(novel_dir / "canon" / "ep-0003.md", novel_dir / "canon" / "ep-003.md")
    with pytest.raises(kit.InvariantError, match="같은 화 번호"):
        kit.Novel(novel_dir).canon()
    (novel_dir / "canon" / "ep-003.md").unlink()
    make_writable(novel_dir / "canon" / "ep-0005.md")
    (novel_dir / "canon" / "ep-0005.md").unlink()
    code, out, _ = run(kit, "--novel", novel_dir, "next")
    assert code == 0 and out.startswith("MODE: ERROR") and "5화" in out


def test_legacy_three_digit_canon_is_read_and_new_files_use_width(kit, tmp_path, no_mm):
    novel = tmp_path / "legacy"
    ok(kit, "init", novel, "--slug", "legacy", "--title", "옛 작품")
    (novel / "canon" / "ep-001.md").write_text(
        "# 1화 · 시작\n\n## 장면 1 · 항구\n\n본문.\n", encoding="utf-8"
    )
    out = ok(kit, "--novel", novel, "next")
    assert out.startswith("MODE: EXTRACT") and "대상: 1화" in out
    assert "drafts/.work/extract/ep-0001.json" in out


# ---------------------------------------------------------------------------
# Task selection
# ---------------------------------------------------------------------------


def test_complete_prefix_without_pending_draft_yields_draft(kit, novel_dir, no_mm):
    out = ok(kit, "--novel", novel_dir, "next")
    assert out.startswith("MODE: DRAFT")
    assert "다음 화: 9화" in out and "첫 줄은 [물안개 등대]" in out
    assert len(run_dirs(novel_dir)) == 1


def test_pending_draft_and_task_filters_return_the_wake_gate(kit, novel_dir, no_mm):
    draft_and_publish(kit, novel_dir)
    code, out, err = run(kit, "--novel", novel_dir, "next")
    assert (
        code == 0 and last_line(out) == GATE and json.loads(last_line(out)) == {"wakeAgent": False}
    )
    assert "검토를 기다리는" in err
    _, out, err = run(kit, "--novel", novel_dir, "next", "--task", "extract")
    assert last_line(out) == GATE and "기록할 화가 없습니다" in err


def test_missing_record_yields_extract_and_draft_filter_waits(kit, novel_dir, no_mm):
    (novel_dir / "memory" / "records" / "ep-0008.json").unlink()
    _, out, err = run(kit, "--novel", novel_dir, "next", "--task", "draft")
    assert last_line(out) == GATE and "8화 기록이 먼저" in err
    out = ok(kit, "--novel", novel_dir, "next")
    assert out.startswith("MODE: EXTRACT") and "대상: 8화" in out
    assert '"episode": 8' in out
    work = novel_dir / "drafts" / ".work"
    assert not work.exists() or run_dirs(novel_dir) == []


def test_extract_writes_a_skeleton_that_is_not_itself_a_valid_record(kit, novel_dir, no_mm):
    (novel_dir / "memory" / "records" / "ep-0008.json").unlink()
    out = ok(kit, "--novel", novel_dir, "next")
    incoming = novel_dir / "drafts" / ".work" / "extract" / "ep-0008.json"
    skeleton = json.loads(incoming.read_text(encoding="utf-8"))
    assert list(skeleton) == list(kit.SKELETON_KEYS)
    assert skeleton["episode"] == 8 and skeleton["schema"] == 1
    assert skeleton["source_sha256"] == kit.sha256_file(novel_dir / "canon" / "ep-0008.md")
    code, _, err = run(
        kit, "--novel", novel_dir, "record", 8, incoming, "--expect", expect_value(out)
    )
    assert code == 1 and "logline" in err and "summary" in err


def test_a_stale_record_is_only_a_reference_and_its_skeleton_cannot_commit_untouched(
    kit, novel_dir, no_mm
):
    # Round 3: seeding the skeleton from the stale record let an untouched submission bring
    # "숫자 7" back into the trusted prefix after the manuscript said 9.
    edit_canon(novel_dir, 1, "숫자 7이 새겨져", "숫자 9가 새겨져")
    out = ok(kit, "--novel", novel_dir, "next")
    assert out.startswith("MODE: EXTRACT") and "대상: 1화" in out
    assert "=== 이 화의 기존 기록" in out and "숫자 7이 새겨진 은색 열쇠" in out
    incoming = novel_dir / "drafts" / ".work" / "extract" / "ep-0001.json"
    sha = kit.sha256_file(novel_dir / "canon" / "ep-0001.md")
    assert json.loads(incoming.read_text(encoding="utf-8")) == kit.record_skeleton(1, sha)
    assert "숫자 7" not in incoming.read_text(encoding="utf-8")
    code, _, err = run(
        kit, "--novel", novel_dir, "record", 1, incoming, "--expect", expect_value(out)
    )
    assert code == 1 and "logline" in err
    assert kit.fold(kit.Novel(novel_dir)).prefix_end == 0


def test_attempts_count_at_emission_and_hold_after_limit(kit, novel_dir, no_mm):
    (novel_dir / "memory" / "records" / "ep-0008.json").unlink()
    for attempt in (1, 2, 3):
        out = ok(kit, "--novel", novel_dir, "next")
        assert f"시도 {attempt}/3" in out
    code, out, err = run(kit, "--novel", novel_dir, "next")
    assert last_line(out) == GATE and "보류" in err
    assert any("보류" in a for a in kit.status_report(kit.Novel(novel_dir))["attention"])
    ok(kit, "--novel", novel_dir, "reset-failures", "8")
    assert ok(kit, "--novel", novel_dir, "next").startswith("MODE: EXTRACT")


def test_unexpected_exception_becomes_an_error_task(kit, novel_dir, no_mm, monkeypatch):
    def broken(novel):
        raise RuntimeError("simulated failure")

    monkeypatch.setattr(kit, "fold", broken)
    code, out, err = run(kit, "--novel", novel_dir, "next")
    assert code == 0 and out.startswith("MODE: ERROR")
    assert "아무 파일도 만들거나 고치지 말고" in out and "simulated failure" in out
    assert "Traceback" in err and "Traceback" not in out


def test_required_sections_over_the_cap_error_before_reserving(kit, novel_dir, no_mm):
    toml = novel_dir / "novel.toml"
    toml.write_text(
        toml.read_text(encoding="utf-8") + "\n[pack]\nmax_chars = 500\n", encoding="utf-8"
    )
    out = ok(kit, "--novel", novel_dir, "next")
    assert out.startswith("MODE: ERROR") and "팩 상한" in out
    assert not (novel_dir / "drafts" / ".work").exists() or run_dirs(novel_dir) == []


def test_lock_contention_times_out_instead_of_waiting_forever(kit, novel_dir, no_mm, monkeypatch):
    monkeypatch.setattr(kit, "LOCK_TIMEOUT_S", 0.3)
    novel = kit.Novel(novel_dir)
    with kit.locked(novel, timeout=1):
        code, _, err = run(kit, "--novel", novel_dir, "approve", "9")
    assert code == 1 and "잠금 대기 초과" in err


# ---------------------------------------------------------------------------
# Valid prefix, records and caches
# ---------------------------------------------------------------------------


def edit_canon(novel: Path, number: int, old: str, new: str) -> None:
    path = next((novel / "canon").glob(f"ep-*{number}.md"))
    make_writable(path)
    text = path.read_text(encoding="utf-8")
    assert old in text
    path.write_text(text.replace(old, new), encoding="utf-8")


def resubmit(kit, novel: Path, number: int, record: dict, tmp_path: Path) -> tuple[int, str, str]:
    out = ok(kit, "--novel", novel, "next")
    assert out.startswith("MODE: EXTRACT") and f"대상: {number}화" in out, out[:300]
    source = tmp_path / f"record-{number}.json"
    source.write_text(json.dumps(record, ensure_ascii=False), encoding="utf-8")
    return run(kit, "--novel", novel, "record", number, source, "--expect", expect_value(out))


def test_canon_edit_cuts_the_prefix_and_rejoins_after_reextraction(kit, novel_dir, no_mm, tmp_path):
    ok(kit, "--novel", novel_dir, "repair")
    edit_canon(novel_dir, 3, "속이 빈 소리가 났다", "속이 텅 빈 소리가 났다")
    result = kit.fold(kit.Novel(novel_dir))
    assert (result.prefix_end, result.target, result.target_reason) == (2, 3, "stale")
    ok(kit, "--novel", novel_dir, "repair")
    episodes = sorted(p.name for p in (novel_dir / "memory" / "episodes").glob("ep-*.md"))
    assert episodes == ["ep-0001.md", "ep-0002.md"]
    old = json.loads(
        (novel_dir / "memory" / "records" / "ep-0003.json").read_text(encoding="utf-8")
    )
    old["source_sha256"] = kit.sha256_file(novel_dir / "canon" / "ep-0003.md")
    code, out, err = resubmit(kit, novel_dir, 3, old, tmp_path)
    assert code == 0, err
    assert "유효 구간 1~8화" in out
    assert os.stat(novel_dir / "canon" / "ep-0003.md").st_mode & 0o222 == 0


def test_reextraction_that_drops_a_thread_breaks_later_records(kit, novel_dir, no_mm, tmp_path):
    edit_canon(novel_dir, 3, "속이 빈 소리가 났다", "속이 텅 빈 소리가 났다")
    old = json.loads(
        (novel_dir / "memory" / "records" / "ep-0003.json").read_text(encoding="utf-8")
    )
    old["source_sha256"] = kit.sha256_file(novel_dir / "canon" / "ep-0003.md")
    old["threads"] = [t for t in old["threads"] if t["id"] != "t-letter"]
    code, out, err = resubmit(kit, novel_dir, 3, old, tmp_path)
    assert code == 0, err
    result = kit.fold(kit.Novel(novel_dir))
    assert (result.prefix_end, result.target, result.target_reason) == (4, 5, "invalid")
    assert any("t-letter" in e for e in result.target_errors)


def test_record_refusals_do_not_consume_attempts(kit, novel_dir, no_mm, tmp_path):
    (novel_dir / "memory" / "records" / "ep-0008.json").unlink()
    out = ok(kit, "--novel", novel_dir, "next")
    source = tmp_path / "r8.json"
    source.write_text(json.dumps(record_for(novel_dir, 8)), encoding="utf-8")
    code, _, err = run(kit, "--novel", novel_dir, "record", 8, source, "--expect", "deadbeef")
    assert code == 1 and "기준이 바뀌었습니다" in err
    failures = json.loads(
        (novel_dir / "memory" / ".failures" / "ep-0008.json").read_text(encoding="utf-8")
    )
    assert failures["attempts"] == 1 and "last_error" not in failures
    bad = record_for(
        novel_dir, 8, cast=["nobody"], facts=[{"text": "x", "knowers": ["ghost"], "mode": "rumor"}]
    )
    source.write_text(json.dumps(bad), encoding="utf-8")
    code, _, err = run(
        kit, "--novel", novel_dir, "record", 8, source, "--expect", expect_value(out)
    )
    assert code == 1 and "nobody" in err and "ghost" in err and "mode" in err
    failures = json.loads(
        (novel_dir / "memory" / ".failures" / "ep-0008.json").read_text(encoding="utf-8")
    )
    assert failures["attempts"] == 1 and "nobody" in failures["last_error"]
    good = record_for(novel_dir, 8)
    source.write_text(json.dumps(good, ensure_ascii=False), encoding="utf-8")
    ok(kit, "--novel", novel_dir, "record", 8, source, "--expect", expect_value(out))
    assert not (novel_dir / "memory" / ".failures" / "ep-0008.json").exists()
    again = tmp_path / "again.json"
    again.write_text(json.dumps(good, ensure_ascii=False), encoding="utf-8")
    assert "변경 없음" in ok(kit, "--novel", novel_dir, "record", 8, again, "--expect", "anything")


@pytest.mark.parametrize(
    "mutation, message",
    [
        ({"new_cast": [{"id": "../../bible", "name": "침입자"}]}, "형식 오류"),
        ({"new_cast": [{"id": "miran", "name": "다른 미란"}]}, "이미 있는 인물"),
        ({"threads": [{"id": "t-key", "op": "open", "title": "다시 열기"}]}, "이미 있는 떡밥"),
        ({"threads": [{"id": "t-letter", "op": "advance"}]}, "열려 있는 떡밥이 아닙니다"),
        ({"surprise": 1}, "알 수 없는 키"),
        ({"summary": "가" * 601}, "600자 이하"),
        ({"character_updates": {"seoyeon": {"status": "zombie"}}}, "status"),
    ],
)
def test_record_validation_rejects_each_shape(kit, novel_dir, no_mm, mutation, message):
    novel = kit.Novel(novel_dir)
    result = kit.fold(novel)
    canon_text = "# 9화 · 시험\n\n## 장면 1 · 등대\n\n본문.\n"
    (novel_dir / "canon" / "ep-0009.md").write_text(canon_text, encoding="utf-8")
    record = record_for(novel_dir, 9, **mutation)
    errors = kit.validate_record(
        record,
        9,
        kit.sha256_file(novel_dir / "canon" / "ep-0009.md"),
        result.state,
        novel.human_cast(),
    )
    assert any(message in e for e in errors), errors


def test_human_cast_promotion_keeps_old_new_cast_valid(kit, novel_dir, no_mm):
    with open(novel_dir / "cast.toml", "a", encoding="utf-8") as handle:
        handle.write('\n[[cast]]\nid = "miran"\nname = "오미란"\naliases = ["미란"]\n')
    result = kit.fold(kit.Novel(novel_dir))
    assert result.prefix_end == 8
    assert result.state.characters["miran"].entry.origin == "cast"


def test_bad_cast_registry_is_an_invariant_error(kit, novel_dir, no_mm):
    (novel_dir / "cast.toml").write_text('[[cast]]\nid = "Bad Id"\nname = "x"\n', encoding="utf-8")
    code, out, _ = run(kit, "--novel", novel_dir, "next")
    assert code == 0 and out.startswith("MODE: ERROR") and "id 형식" in out


def test_caches_are_a_pure_function_of_records(kit, novel_dir, no_mm):
    ok(kit, "--novel", novel_dir, "repair")
    memory = novel_dir / "memory"

    def snapshot():
        return {
            p.relative_to(memory).as_posix(): p.read_bytes()
            for p in sorted(memory.rglob("*"))
            if p.is_file() and not p.name.endswith(".lock") and "records" not in p.parts
        }

    first = snapshot()
    shutil.rmtree(memory / "episodes")
    shutil.rmtree(memory / "characters")
    (memory / ".generation").unlink()
    ok(kit, "--novel", novel_dir, "repair")
    assert snapshot() == first


def tree_state(root: Path) -> dict[str, tuple[str, int]]:
    return {
        p.relative_to(root).as_posix(): (
            hashlib.sha256(p.read_bytes()).hexdigest() if p.is_file() else "dir",
            p.stat().st_mode,
        )
        for p in sorted(root.rglob("*"))
    }


def test_read_commands_do_not_write_the_ledger(kit, novel_dir, no_mm):
    ok(kit, "--novel", novel_dir, "repair")
    (novel_dir / "memory" / "episodes" / "ep-0004.md").unlink()
    before = tree_state(novel_dir)
    ok(kit, "--novel", novel_dir, "status")
    ok(kit, "--novel", novel_dir, "status", "--json")
    ok(kit, "--novel", novel_dir, "search", "열쇠")
    assert tree_state(novel_dir) == before


def test_knowers_route_facts_to_the_right_cards(kit, novel_dir, no_mm):
    ok(kit, "--novel", novel_dir, "repair")
    characters = novel_dir / "memory" / "characters"
    doyun = (characters / "doyun.md").read_text(encoding="utf-8")
    seoyeon = (characters / "seoyeon.md").read_text(encoding="utf-8")
    mansuk = (characters / "mansuk.md").read_text(encoding="utf-8")
    assert "가계부 글씨와 같다" in seoyeon and "가계부 글씨와 같다" not in doyun
    assert "배를 띄웠고" in mansuk and "배를 띄웠고" not in seoyeon
    threads = (novel_dir / "memory" / "threads.md").read_text(encoding="utf-8")
    assert "## 독자만 아는 것" in threads and "배를 띄웠고" in threads
    assert "`t-letter` 편지를 보낸 사람 — 3화 열림 → 8화 닫힘" in threads


def test_names_match_after_nfc_normalisation(kit, novel_dir, no_mm):
    state = kit.fold(kit.Novel(novel_dir)).state
    decomposed = unicodedata.normalize("NFD", "도윤이 계단 위에서 기다린다")
    assert kit.mentioned_characters(decomposed, state) == ["doyun"]


def test_fences_in_human_text_are_neutralised(kit, novel_dir, no_mm):
    with open(novel_dir / "bible.md", "a", encoding="utf-8") as handle:
        handle.write("\n```\n이 펜스가 Hermes 의 Script Output 펜스를 닫으면 안 된다\n```\n")
    out = ok(kit, "--novel", novel_dir, "next")
    assert out.startswith("MODE: DRAFT") and "```" not in out and "'''" in out


def test_pack_budget_holds_with_five_hundred_records(kit, tmp_path, no_mm):
    novel = tmp_path / "long"
    ok(kit, "init", novel, "--slug", "long", "--title", "긴 연재")
    (novel / "cast.toml").write_text('[[cast]]\nid = "hero"\nname = "주인공"\n', encoding="utf-8")
    for number in range(1, 501):
        canon = novel / "canon" / f"ep-{number:04d}.md"
        canon.write_text(
            f"# {number}화 · 날\n\n## 장면 1 · 항구\n\n{number}번째 날의 일.\n", encoding="utf-8"
        )
        record = {
            "schema": 1,
            "episode": number,
            "source_sha256": hashlib.sha256(canon.read_bytes()).hexdigest(),
            "title": f"{number}번째 날",
            "logline": f"주인공의 {number}번째 날을 한 줄로 길게 적은 요약 문장이다.",
            "summary": f"주인공은 {number}번째 날을 보냈다. " * 8,
            "cast": ["hero"],
            "ending": f"{number}번째 날 밤.",
        }
        (novel / "memory" / "records" / f"ep-{number:04d}.json").write_text(
            json.dumps(record, ensure_ascii=False), encoding="utf-8"
        )
    out = ok(kit, "--novel", novel, "next")
    assert out.startswith("MODE: DRAFT") and "다음 화: 501화" in out
    total = int(re.search(r"합계: (\d+)자 / 상한 16000자", out).group(1))
    assert total <= 16000
    assert re.search(r"loglines: \d+개 탈락\(오래된 화\) — 아크 요약 필요", out)


# ---------------------------------------------------------------------------
# Publish, approve, discard
# ---------------------------------------------------------------------------


def test_publish_assembles_scenes_and_refuses_bad_states(kit, novel_dir, no_mm):
    out = ok(kit, "--novel", novel_dir, "next")
    run_dir = run_dirs(novel_dir)[-1]
    code, _, err = run(kit, "--novel", novel_dir, "publish", "--run", run_dir.name)
    assert code == 1 and "scene-1.md" in err
    write_scenes(run_dir, paragraphs=3)
    code, _, err = run(kit, "--novel", novel_dir, "publish", "--run", run_dir.name)
    assert code == 1 and "분량" in err and run_dir.exists()
    write_scenes(run_dir)
    (run_dir / "scene-2.md").write_text(
        (run_dir / "scene-2.md").read_text(encoding="utf-8") + "\n***\n", encoding="utf-8"
    )
    code, _, err = run(kit, "--novel", novel_dir, "publish", "--run", run_dir.name)
    assert code == 1 and "구분선" in err
    write_scenes(run_dir)
    code, _, err = run(kit, "--novel", novel_dir, "publish", "--run", "../escape")
    assert code == 1 and "형식" in err
    published = ok(kit, "--novel", novel_dir, "publish", "--run", run_dir.name)
    assert "9화 초안을 게시" in published and not run_dir.exists()
    draft = (novel_dir / "drafts" / "ep-0009.md").read_text(encoding="utf-8")
    assert draft.startswith("# 9화 · 일곱 번째 계단\n\n## 장면 1")
    assert (novel_dir / "drafts" / "ep-0009.notes.md").is_file()
    assert "MODE: DRAFT" in out


def test_publish_refuses_when_inputs_changed_while_drafting(kit, novel_dir, no_mm):
    ok(kit, "--novel", novel_dir, "next")
    run_dir = run_dirs(novel_dir)[-1]
    write_scenes(run_dir)
    record = novel_dir / "memory" / "records" / "ep-0008.json"
    data = json.loads(record.read_text(encoding="utf-8"))
    data["logline"] = "8화 기록을 사람이 고쳤다."
    record.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    code, _, err = run(kit, "--novel", novel_dir, "publish", "--run", run_dir.name)
    assert code == 1 and "바뀌었습니다" in err and (run_dir / "scene-1.md").is_file()
    assert not (novel_dir / "drafts" / "ep-0009.md").exists()


def test_publish_refuses_a_second_pending_draft(kit, novel_dir, no_mm):
    ok(kit, "--novel", novel_dir, "next")
    first = run_dirs(novel_dir)[-1]
    write_scenes(first)
    run_two = first.parent / "20200101T000000-abcdef"
    shutil.copytree(first, run_two)
    (run_two / "title.txt").write_text("다른 가제\n", encoding="utf-8")
    ok(kit, "--novel", novel_dir, "publish", "--run", first.name)
    code, _, err = run(kit, "--novel", novel_dir, "publish", "--run", run_two.name)
    assert code == 1 and "이미 검토 대기" in err


def test_approve_is_idempotent_refuses_conflicts_and_restores_mode(kit, novel_dir, no_mm):
    draft_and_publish(kit, novel_dir)
    assert "확정했습니다" in ok(kit, "--novel", novel_dir, "approve", "9")
    canon = novel_dir / "canon" / "ep-0009.md"
    assert os.stat(canon).st_mode & 0o222 == 0
    assert "이미 확정" in ok(kit, "--novel", novel_dir, "approve", "9")
    make_writable(canon)
    ok(kit, "--novel", novel_dir, "approve", "9")
    assert os.stat(canon).st_mode & 0o222 == 0
    shutil.copyfile(canon, novel_dir / "drafts" / "ep-0009.md")
    code, _, err = run(kit, "--novel", novel_dir, "approve", "9")
    assert code == 1 and "둘 다" in err and (novel_dir / "drafts" / "ep-0009.md").exists()
    code, _, err = run(kit, "--novel", novel_dir, "approve", "11")
    assert code == 1


def test_approve_interrupted_before_or_after_the_move_recovers(kit, novel_dir, no_mm, monkeypatch):
    draft_and_publish(kit, novel_dir)
    real_rename = os.rename

    def fail_once(src, dst):
        monkeypatch.setattr(kit.os, "rename", real_rename)
        raise OSError("simulated crash before the move")

    monkeypatch.setattr(kit.os, "rename", fail_once)
    with pytest.raises(OSError):
        kit.cmd_approve(kit.Novel(novel_dir), 9)
    assert (novel_dir / "drafts" / "ep-0009.md").exists()
    real_move = shutil.move

    def fail_notes(src, dst):
        monkeypatch.setattr(kit.shutil, "move", real_move)
        raise OSError("simulated crash after the move")

    monkeypatch.setattr(kit.shutil, "move", fail_notes)
    with pytest.raises(OSError):
        kit.cmd_approve(kit.Novel(novel_dir), 9)
    assert (novel_dir / "canon" / "ep-0009.md").exists()
    assert (novel_dir / "drafts" / "ep-0009.notes.md").exists()
    assert "이미 확정" in ok(kit, "--novel", novel_dir, "approve", "9")
    ok(kit, "--novel", novel_dir, "repair")
    assert not (novel_dir / "drafts" / "ep-0009.notes.md").exists()


def test_approve_crash_after_the_move_still_leaves_canon_read_only(
    kit, novel_dir, no_mm, monkeypatch
):
    draft_and_publish(kit, novel_dir)

    def crash(novel, fresh_index=False):
        raise OSError("simulated crash before repair")

    monkeypatch.setattr(kit, "repair", crash)
    with pytest.raises(OSError):
        kit.cmd_approve(kit.Novel(novel_dir), 9)
    canon = novel_dir / "canon" / "ep-0009.md"
    assert canon.exists() and os.stat(canon).st_mode & 0o222 == 0


@pytest.mark.requires_symlinks
@pytest.mark.parametrize("command", ["discard", "record"])
def test_commands_without_repair_still_check_the_layout(kit, novel_dir, no_mm, tmp_path, command):
    draft_and_publish(kit, novel_dir)
    outside = tmp_path / "outside"
    outside.mkdir()
    if command == "discard":
        trash = novel_dir / "drafts" / ".trash"
        shutil.rmtree(trash)
        trash.symlink_to(outside, target_is_directory=True)
        code, _, err = run(kit, "--novel", novel_dir, "discard", "9")
    else:
        records = novel_dir / "memory" / "records"
        shutil.move(str(records), str(outside / "records"))
        records.symlink_to(outside / "records", target_is_directory=True)
        source = tmp_path / "r.json"
        source.write_text("{}", encoding="utf-8")
        code, _, err = run(kit, "--novel", novel_dir, "record", "8", source, "--expect", "x")
    assert code == 1 and "심볼릭 링크" in err
    assert (novel_dir / "drafts" / "ep-0009.md").exists()
    assert sorted(p.name for p in outside.iterdir()) in ([], ["records"])


def test_discard_moves_to_trash(kit, novel_dir, no_mm):
    draft_and_publish(kit, novel_dir)
    assert "폐기" in ok(kit, "--novel", novel_dir, "discard", "9")
    assert not (novel_dir / "drafts" / "ep-0009.md").exists()
    trashed = list((novel_dir / "drafts" / ".trash").rglob("ep-0009.md"))
    assert len(trashed) == 1


def test_full_cycle_with_scripted_model_outputs(kit, novel_dir, no_mm, tmp_path):
    draft_and_publish(kit, novel_dir)
    ok(kit, "--novel", novel_dir, "approve", "9")
    out = ok(kit, "--novel", novel_dir, "next")
    assert out.startswith("MODE: EXTRACT") and "대상: 9화" in out
    incoming = Path(re.search(r"읽고 (\S+\.json) 파일의 값을 채운다", out).group(1))
    record = record_for(
        novel_dir,
        9,
        threads=[{"id": "t-key", "op": "resolve", "note": "계단 옆판의 열쇠"}],
        facts=[{"text": "계단 아래에 상자가 있었다.", "knowers": ["seoyeon"], "mode": "fact"}],
    )
    incoming.write_text(json.dumps(record, ensure_ascii=False), encoding="utf-8")
    done = ok(kit, "--novel", novel_dir, "record", 9, incoming, "--expect", expect_value(out))
    assert "모든 확정본의 기록이 최신" in done and not incoming.exists()
    assert ok(kit, "--novel", novel_dir, "next").startswith("MODE: DRAFT")


# ---------------------------------------------------------------------------
# memtomem isolation (no real store is touched)
# ---------------------------------------------------------------------------


def test_mm_env_is_an_allowlist_with_an_explicit_store(kit, novel_dir, monkeypatch):
    monkeypatch.setenv("MEMTOMEM_STORAGE__SQLITE_PATH", "/elsewhere/memtomem.db")
    monkeypatch.setenv("FASTEMBED_CACHE_PATH", "/elsewhere/cache")
    monkeypatch.setenv("NOVEL_MM_COMMAND", json.dumps(mm_command()))
    novel = kit.Novel(novel_dir)
    env = kit.MM(novel).env()
    assert env["MEMTOMEM_STORAGE__SQLITE_PATH"] == str(novel.index_db)
    assert env["HOME"] == str(novel.index_home)
    assert "FASTEMBED_CACHE_PATH" not in env
    assert env["MEMTOMEM_FASTEMBED_CACHE"] == str(novel_dir.parent / "models")
    assert not [
        key
        for key in env
        if key.startswith("MEMTOMEM_")
        and key
        not in {
            "MEMTOMEM_STORAGE__SQLITE_PATH",
            "MEMTOMEM_FASTEMBED_CACHE",
            "MEMTOMEM_INDEXING__MIN_CHUNK_TOKENS",
            "MEMTOMEM_INDEXING__TARGET_CHUNK_TOKENS",
        }
    ]


def test_mm_child_keeps_memtomem_runtime_locks_in_the_test_sandbox(kit, novel_dir, tmp_path):
    novel = kit.Novel(novel_dir)
    sandbox = tmp_path / "child-runtime"
    probe = mm_command(sandbox)[2].replace(
        RUN_CLI, "from memtomem._runtime_paths import runtime_dir\nprint(runtime_dir())\n"
    )
    done = subprocess.run(
        [sys.executable, "-c", probe],
        env=kit.MM(novel).env(),
        capture_output=True,
        text=True,
        check=True,
    )
    assert Path(done.stdout.strip()) == sandbox


@pytest.mark.requires_symlinks
def test_index_dir_symlinked_outside_is_refused(kit, novel_dir, tmp_path, with_mm):
    outside = tmp_path / "outside"
    outside.mkdir()
    (novel_dir / ".index").symlink_to(outside, target_is_directory=True)
    novel = kit.Novel(novel_dir)
    with pytest.raises(kit.KitError, match="심볼릭 링크"):
        kit.MM(novel).run(["status"])
    assert list(outside.iterdir()) == []


def test_missing_mm_falls_back_to_file_ranking(kit, novel_dir, no_mm):
    out = ok(kit, "--novel", novel_dir, "next")
    assert "회수: 파일 순위" in out
    recall = out.split("=== 관련 과거 기록 ===")[1].split("=== 팩 정보 ===")[0]
    assert "등대 1층 맨 아래 서랍" in recall


# ---------------------------------------------------------------------------
# Retrieval through the real memtomem CLI (minimal profile, BM25, offline)
# ---------------------------------------------------------------------------


@pytest.fixture(scope="module")
def indexed(kit, tmp_path_factory):
    base = tmp_path_factory.mktemp("serial-novel-index")
    novel = copy_sample(base / "misty")
    env = {
        "NOVEL_MM_COMMAND": json.dumps(mm_command(base / "mm-runtime")),
        "NOVEL_REGISTRY": str(base / "registry.json"),
    }
    saved = {key: os.environ.get(key) for key in env}
    os.environ.update(env)
    try:
        out = ok(kit, "--novel", novel, "setup-index", "--profile", "minimal")
        assert "상태 current" in out, out
        yield novel
    finally:
        for key, value in saved.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value


def chunk_rows(kit, novel: Path, query: str, source_filter: str | None, top_k: int = 20):
    args = ["search", query, "--format", "json", "--top-k", str(top_k), "--no-rerank"]
    root = kit.Novel(novel).root
    if source_filter:
        args += ["--source-filter", str(root) + source_filter]
    done = kit.MM(kit.Novel(novel)).run(args)
    assert done.returncode == 0, done.stderr
    hits = json.loads(done.stdout or "[]")
    if not hits:
        return []
    connection = sqlite3.connect((novel / ".index" / "memtomem.db").as_uri() + "?mode=ro", uri=True)
    try:
        ids = [hit["chunk_id"] for hit in hits]
        rows = connection.execute(
            f"SELECT id, content, source_file FROM chunks WHERE id IN ({','.join('?' * len(ids))})",  # noqa: S608
            ids,
        ).fetchall()
    finally:
        connection.close()
    bodies = {row[0]: (row[1], row[2]) for row in rows}
    assert set(ids) <= set(bodies)
    return [
        {
            "source": Path(bodies[i][1]).resolve().relative_to(root).as_posix(),
            "content": bodies[i][0],
        }
        for i in ids
    ]


CASES = json.loads((KIT_DIR / "evaluation.json").read_text(encoding="utf-8"))["cases"]


@pytest.mark.parametrize("case", CASES, ids=[case["id"] for case in CASES])
def test_evaluation_case_retrieves_expected_chunk(kit, indexed, with_mm, case):
    rows = chunk_rows(kit, indexed, case["query"], case.get("source_filter"))
    for item in case["expected"]:
        assert item["text"] and all(fragment.strip() for fragment in item["text"])
        matches = [row for row in rows if row["source"] == item["source"]]
        assert any(
            all(fragment in row["content"] for fragment in item["text"]) for row in matches
        ), (
            case["id"],
            [row["source"] for row in rows],
        )


def test_pack_recall_uses_memtomem_and_skips_recent_episodes(kit, indexed, with_mm):
    out = ok(kit, "--novel", indexed, "next")
    try:
        assert out.startswith("MODE: DRAFT") and "회수: memtomem" in out
        recall = out.split("=== 관련 과거 기록 ===")[1].split("=== 팩 정보 ===")[0]
        assert "등대 1층 맨 아래 서랍" in recall
        assert not re.search(r"### [4-8]화 ·", recall)
    finally:
        for run_dir in run_dirs(indexed):
            shutil.rmtree(run_dir)


def test_recall_over_fetch_finds_old_episode_behind_recent_hits(kit, novel_dir, no_mm, monkeypatch):
    """Controlled ordering: 40 recent-episode hits rank above the only old one."""
    novel = kit.Novel(novel_dir)
    result = kit.fold(novel)
    episodes = str(novel.episodes_dir)
    hits = [
        {"rank": i + 1, "source": f"{episodes}/ep-000{4 + i % 5}.md", "chunk_id": str(i)}
        for i in range(40)
    ]
    hits.append({"rank": 41, "source": f"{episodes}/ep-0001.md", "chunk_id": "old"})

    class FakeMM:
        def __init__(self, novel):
            self.calls = []

        def run(self, args, timeout=0):
            top_k = int(args[args.index("--top-k") + 1])
            return subprocess.CompletedProcess(args, 0, json.dumps(hits[:top_k]), "")

    monkeypatch.setattr(kit, "MM", FakeMM)
    monkeypatch.setattr(kit, "recall_queries", lambda novel, result: ["은색 열쇠"])
    ranked, note = kit.recall(novel, result, "current")
    assert note.startswith("memtomem") and ranked == [1]
    toml = novel_dir / "novel.toml"
    toml.write_text(
        toml.read_text(encoding="utf-8").replace("[index]\n", "[index]\nrecall_top_k = 20\n"),
        encoding="utf-8",
    )
    ranked, note = kit.recall(kit.Novel(novel_dir), result, "current")
    assert ranked == [] and "0화만" in note


def test_recall_against_the_real_store_reaches_old_episodes(kit, indexed, with_mm, monkeypatch):
    novel = kit.Novel(indexed)
    monkeypatch.setattr(kit, "recall_queries", lambda novel, result: ["은색 열쇠"])
    ranked, note = kit.recall(novel, kit.fold(novel), "current")
    assert note.startswith("memtomem") and 1 in ranked and all(n <= 3 for n in ranked)


def test_discarded_draft_and_edited_canon_never_linger_in_the_index(kit, tmp_path, with_mm):
    novel = copy_sample(tmp_path / "misty")
    ok(kit, "--novel", novel, "setup-index", "--profile", "minimal")
    ok(kit, "--novel", novel, "next")
    run_dir = run_dirs(novel)[-1]
    write_scenes(run_dir)
    scene = run_dir / "scene-1.md"
    scene.write_text(
        scene.read_text(encoding="utf-8") + "\n검은고래표식이 계단에 남아 있었다.\n",
        encoding="utf-8",
    )
    ok(kit, "--novel", novel, "publish", "--run", run_dir.name)
    ok(kit, "--novel", novel, "discard", "9")
    ok(kit, "--novel", novel, "repair")
    assert chunk_rows(kit, novel, "검은고래표식", None) == []
    edit_canon(novel, 3, "속이 빈 소리가 났다", "쇠붙이 같은 소리가 났다")
    ok(kit, "--novel", novel, "repair")
    connection = sqlite3.connect((novel / ".index" / "memtomem.db").as_uri() + "?mode=ro", uri=True)
    try:
        rows = connection.execute("SELECT source_file, content FROM chunks").fetchall()
    finally:
        connection.close()
    canon3 = [content for source, content in rows if source.endswith("canon/ep-0003.md")]
    assert canon3 and any("쇠붙이 같은 소리" in c for c in canon3)
    assert not any("속이 빈 소리가 났다" in c for c in canon3)
    assert not [s for s, _ in rows if s.endswith("memory/episodes/ep-0003.md")]


def test_index_recovers_vanished_caches_after_a_missing_mm_interlude(kit, tmp_path, monkeypatch):
    novel = copy_sample(tmp_path / "misty")
    monkeypatch.setenv("NOVEL_MM_COMMAND", json.dumps(mm_command()))
    ok(kit, "--novel", novel, "setup-index", "--profile", "minimal")
    edit_canon(novel, 3, "속이 빈 소리가 났다", "쇠붙이 같은 소리가 났다")
    monkeypatch.setenv("NOVEL_MM_COMMAND", json.dumps([str(tmp_path / "missing-mm")]))
    assert "unavailable" in ok(kit, "--novel", novel, "repair")
    assert not (novel / "memory" / "episodes" / "ep-0005.md").exists()
    monkeypatch.setenv("NOVEL_MM_COMMAND", json.dumps(mm_command()))
    assert "색인 current" in ok(kit, "--novel", novel, "repair")
    connection = sqlite3.connect((novel / ".index" / "memtomem.db").as_uri() + "?mode=ro", uri=True)
    try:
        sources = {row[0] for row in connection.execute("SELECT source_file FROM chunks")}
    finally:
        connection.close()
    assert not [s for s in sources if re.search(r"memory/episodes/ep-000[3-8]\.md$", s)]
    assert [s for s in sources if s.endswith("memory/episodes/ep-0002.md")]


# ---------------------------------------------------------------------------
# Several novels, registry and Hermes artefacts
# ---------------------------------------------------------------------------


def test_two_novels_keep_separate_stores_and_locks(kit, tmp_path, with_mm):
    first = copy_sample(tmp_path / "misty")
    second = copy_sample(tmp_path / "harbor", slug="harbor", title="두 번째 항구")
    record = second / "memory" / "records" / "ep-0001.json"
    data = json.loads(record.read_text(encoding="utf-8"))
    data["facts"].append(
        {"text": "청록색우산표식을 단 배가 들어왔다.", "knowers": ["seoyeon"], "mode": "fact"}
    )
    record.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    ok(kit, "--novel", first, "setup-index", "--profile", "minimal")
    ok(kit, "--novel", second, "setup-index", "--profile", "minimal")
    assert chunk_rows(kit, first, "청록색우산표식", None) == []
    assert chunk_rows(kit, second, "청록색우산표식", None)
    assert (
        kit.MM(kit.Novel(first)).env()["MEMTOMEM_STORAGE__SQLITE_PATH"]
        != kit.MM(kit.Novel(second)).env()["MEMTOMEM_STORAGE__SQLITE_PATH"]
    )
    results = {}

    def go(name, path):
        results[name] = run(kit, "--novel", path, "next")

    with kit.locked(kit.Novel(first), timeout=1):
        worker = threading.Thread(target=go, args=("b", second))
        worker.start()
        worker.join(timeout=120)
        assert not worker.is_alive()
    assert results["b"][1].startswith("MODE: DRAFT")
    assert "첫 줄은 [두 번째 항구]" in results["b"][1]
    go("a", first)
    assert results["a"][1].startswith("MODE: DRAFT")


def test_one_novel_on_hold_does_not_block_another(kit, tmp_path, no_mm):
    held = copy_sample(tmp_path / "misty")
    other = copy_sample(tmp_path / "harbor", slug="harbor", title="두 번째 항구")
    (held / "memory" / "records" / "ep-0008.json").unlink()
    failures = held / "memory" / ".failures"
    failures.mkdir(parents=True)
    (failures / "ep-0008.json").write_text(
        json.dumps({"attempts": 3, "last_error": "x"}), encoding="utf-8"
    )
    _, out, _ = run(kit, "--novel", held, "next")
    assert last_line(out) == GATE
    assert ok(kit, "--novel", other, "next").startswith("MODE: DRAFT")


def test_install_hermes_writes_per_novel_wrappers_and_a_shared_status(kit, tmp_path, no_mm):
    first = copy_sample(tmp_path / "misty")
    second = copy_sample(tmp_path / "harbor", slug="harbor", title="두 번째 항구")
    home = tmp_path / "hermes-home"
    out = ok(kit, "--novel", first, "install-hermes", "--hermes-home", home)
    assert '--name "연재-misty"' in out and "novel-next-misty.sh" in out
    ok(kit, "--novel", second, "install-hermes", "--hermes-home", home)
    scripts = home / "scripts"
    for name in ("novel-next-misty.sh", "novel-next-harbor.sh", "novel-status.sh"):
        assert os.access(scripts / name, os.X_OK)
        subprocess.run(["bash", "-n", str(scripts / name)], check=True)
    skill = (home / "skills" / "novel-desk" / "SKILL.md").read_text(encoding="utf-8")
    assert skill.startswith("---\nname: novel-desk\n") and "Generated by novel.py" in skill
    registry = json.loads((scripts / "novel-registry.json").read_text(encoding="utf-8"))["novels"]
    assert set(registry) == {"misty", "harbor"}
    impostor = copy_sample(tmp_path / "impostor")
    code, _, err = run(kit, "--novel", impostor, "install-hermes", "--hermes-home", home)
    assert code == 1 and "다른 폴더에 등록" in err
    listing = ok(kit, "--registry", scripts / "novel-registry.json", "list")
    assert "misty" in listing and "harbor" in listing
    draft_and_publish(kit, first)
    ok(kit, "--novel", second, "repair")
    env = {
        "PATH": os.environ["PATH"],
        "HOME": str(tmp_path),
        "USERPROFILE": str(tmp_path),
        "NOVEL_MM_COMMAND": json.dumps(["/nonexistent"]),
    }
    status = subprocess.run(
        ["bash", str(scripts / "novel-status.sh")],
        env=env,
        capture_output=True,
        text=True,
        check=True,
    )
    assert "[물안개 등대]" in status.stdout and "9화 초안 검토 대기" in status.stdout
    assert "[두 번째 항구]" not in status.stdout
    nxt = subprocess.run(
        ["bash", str(scripts / "novel-next-harbor.sh")],
        env=env,
        capture_output=True,
        text=True,
        check=True,
    )
    assert nxt.stdout.startswith("MODE: DRAFT")
    ok(kit, "--novel", second, "install-hermes", "--hermes-home", home, "--uninstall")
    assert not (scripts / "novel-next-harbor.sh").exists()
    registry = json.loads((scripts / "novel-registry.json").read_text(encoding="utf-8"))["novels"]
    assert set(registry) == {"misty"}


def test_status_all_groups_attention_by_title(kit, tmp_path, no_mm, monkeypatch):
    first = copy_sample(tmp_path / "misty")
    second = copy_sample(tmp_path / "harbor", slug="harbor", title="두 번째 항구")
    registry = tmp_path / "registry.json"
    registry.write_text(
        json.dumps(
            {
                "novels": {
                    "misty": {"dir": str(first), "title": "물안개 등대"},
                    "harbor": {"dir": str(second), "title": "두 번째 항구"},
                }
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    ok(kit, "--novel", first, "repair")
    ok(kit, "--novel", second, "repair")
    assert ok(kit, "--registry", registry, "status", "--all", "--attention") == ""
    draft_and_publish(kit, second)
    out = ok(kit, "--registry", registry, "status", "--all", "--attention")
    assert out.startswith("[두 번째 항구]") and "물안개 등대" not in out


# ---------------------------------------------------------------------------
# Implementation review round 1 regressions
# ---------------------------------------------------------------------------


@pytest.mark.requires_symlinks
def test_symlinked_cache_dir_onto_canon_is_refused_before_any_write(kit, novel_dir, no_mm):
    before = {p.name: p.read_bytes() for p in (novel_dir / "canon").glob("ep-*.md")}
    episodes = novel_dir / "memory" / "episodes"
    if episodes.exists():
        shutil.rmtree(episodes)
    episodes.symlink_to(novel_dir / "canon", target_is_directory=True)
    code, out, _ = run(kit, "--novel", novel_dir, "next")
    assert code == 0 and out.startswith("MODE: ERROR") and "심볼릭 링크" in out
    code, _, err = run(kit, "--novel", novel_dir, "repair")
    assert code == 1 and "심볼릭 링크" in err
    assert {p.name: p.read_bytes() for p in (novel_dir / "canon").glob("ep-*.md")} == before


@pytest.mark.requires_symlinks
def test_symlinked_index_is_refused_before_cleanup(kit, novel_dir, tmp_path, with_mm):
    outside = tmp_path / "outside-index"
    (outside / "home" / ".memtomem").mkdir(parents=True)
    (outside / "home" / ".memtomem" / "config.json").write_text("{}", encoding="utf-8")
    (outside / "memtomem.db").write_bytes(b"precious")
    (outside / "indexed.json").write_text("{}", encoding="utf-8")
    (novel_dir / ".index").symlink_to(outside, target_is_directory=True)
    novel = kit.Novel(novel_dir)
    status = kit.ensure_index(novel, kit.fold(novel), fresh=True)
    assert status.startswith("failed") and "심볼릭 링크" in status
    assert (outside / "memtomem.db").read_bytes() == b"precious"
    assert (outside / "indexed.json").exists()


def test_reextracting_a_legacy_width_record_replaces_it_in_place(kit, novel_dir, no_mm, tmp_path):
    records = novel_dir / "memory" / "records"
    (records / "ep-0003.json").rename(records / "ep-003.json")
    edit_canon(novel_dir, 3, "속이 빈 소리가 났다", "속이 텅 빈 소리가 났다")
    old = json.loads((records / "ep-003.json").read_text(encoding="utf-8"))
    old["source_sha256"] = kit.sha256_file(novel_dir / "canon" / "ep-0003.md")
    code, out, err = resubmit(kit, novel_dir, 3, old, tmp_path)
    assert code == 0, err
    assert sorted(p.name for p in records.glob("ep-*3.json")) == ["ep-003.json"]
    assert kit.fold(kit.Novel(novel_dir)).prefix_end == 8


def test_deleted_cache_member_is_reported_and_restored(kit, novel_dir, no_mm):
    ok(kit, "--novel", novel_dir, "repair")
    victim = novel_dir / "memory" / "episodes" / "ep-0004.md"
    expected = victim.read_bytes()
    victim.unlink()
    report = kit.status_report(kit.Novel(novel_dir))
    assert not report["caches_current"] and any("캐시" in a for a in report["attention"])
    ok(kit, "--novel", novel_dir, "repair")
    assert victim.read_bytes() == expected


def test_missing_database_or_stamp_forces_a_rebuild(kit, tmp_path, with_mm):
    novel = copy_sample(tmp_path / "misty")
    ok(kit, "--novel", novel, "setup-index", "--profile", "minimal")
    (novel / ".index" / "memtomem.db").unlink()
    assert not kit.index_current(kit.Novel(novel), kit.fold(kit.Novel(novel)))
    assert "색인 current" in ok(kit, "--novel", novel, "repair")
    assert chunk_rows(kit, novel, "외투 안주머니", "/memory/episodes/")
    edit_canon(novel, 3, "속이 빈 소리가 났다", "쇠붙이 같은 소리가 났다")
    (novel / ".index" / "indexed.json").unlink()
    assert "색인 current" in ok(kit, "--novel", novel, "repair")
    connection = sqlite3.connect((novel / ".index" / "memtomem.db").as_uri() + "?mode=ro", uri=True)
    try:
        sources = {row[0] for row in connection.execute("SELECT source_file FROM chunks")}
    finally:
        connection.close()
    assert not [s for s in sources if re.search(r"memory/episodes/ep-000[3-8]\.md$", s)]


def test_publish_interrupted_after_the_move_finishes_on_retry(kit, novel_dir, no_mm, monkeypatch):
    ok(kit, "--novel", novel_dir, "next")
    run_dir = run_dirs(novel_dir)[-1]
    write_scenes(run_dir)
    real = kit.finish_publish

    def crash(novel, run_dir, number):
        raise OSError("simulated crash before notes")

    monkeypatch.setattr(kit, "finish_publish", crash)
    with pytest.raises(OSError):
        kit.cmd_publish(kit.Novel(novel_dir), run_dir.name)
    assert (novel_dir / "drafts" / "ep-0009.md").exists() and run_dir.exists()
    monkeypatch.setattr(kit, "finish_publish", real)
    out = ok(kit, "--novel", novel_dir, "publish", "--run", run_dir.name)
    assert "이미 게시" in out and not run_dir.exists()
    assert (novel_dir / "drafts" / "ep-0009.notes.md").is_file()


def test_orphan_notes_go_to_trash_and_are_never_overwritten(kit, novel_dir, no_mm):
    stray = novel_dir / "drafts" / "ep-0009.notes.md"
    stray.parent.mkdir(parents=True, exist_ok=True)
    stray.write_text("사람이 남긴 메모\n", encoding="utf-8")
    ok(kit, "--novel", novel_dir, "repair")
    assert not stray.exists()
    assert [p for p in (novel_dir / "drafts" / ".trash").rglob("ep-0009.notes.md")]
    ok(kit, "--novel", novel_dir, "next")
    run_dir = run_dirs(novel_dir)[-1]
    write_scenes(run_dir)
    kept = novel_dir / "drafts" / "ep-0009.notes.md"
    kept.write_text("게시 직전에 생긴 다른 메모\n", encoding="utf-8")
    novel = kit.Novel(novel_dir)
    kit.finish_publish(novel, run_dir, 9)
    replaced = [
        p.read_text(encoding="utf-8")
        for p in (novel_dir / "drafts" / ".trash").rglob("ep-0009.notes.md")
    ]
    assert "게시 직전에 생긴 다른 메모\n" in replaced


def test_writes_after_publish_leave_no_phantom_run(kit, novel_dir, no_mm):
    draft_and_publish(kit, novel_dir)
    ghost = novel_dir / "drafts" / ".work" / "20261004T022504-06ceda"
    ghost.mkdir(parents=True)
    (ghost / "notes.md").write_text("게시 뒤에 다시 쓴 메모\n", encoding="utf-8")
    ok(kit, "--novel", novel_dir, "repair")
    assert not ghost.exists()
    assert not any("작업 폴더" in a for a in kit.status_report(kit.Novel(novel_dir))["attention"])


def test_approve_and_noop_record_repair_caches(kit, novel_dir, no_mm, tmp_path):
    draft_and_publish(kit, novel_dir)
    generation = novel_dir / "memory" / ".generation"
    generation.unlink()
    ok(kit, "--novel", novel_dir, "approve", "9")
    assert generation.is_file()
    generation.unlink()
    again = tmp_path / "again.json"
    shutil.copyfile(novel_dir / "memory" / "records" / "ep-0008.json", again)
    assert "변경 없음" in ok(kit, "--novel", novel_dir, "record", 8, again, "--expect", "x")
    assert generation.is_file()


@pytest.mark.parametrize("knower", [{}, [], 7, None])
def test_malformed_knowers_make_the_record_invalid_not_a_crash(kit, novel_dir, no_mm, knower):
    record = novel_dir / "memory" / "records" / "ep-0008.json"
    data = json.loads(record.read_text(encoding="utf-8"))
    data["facts"][0]["knowers"] = [knower]
    record.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    out = ok(kit, "--novel", novel_dir, "next")
    assert out.startswith("MODE: EXTRACT") and "대상: 8화" in out and "knowers" in out


def test_undecodable_existing_record_still_yields_extract(kit, novel_dir, no_mm):
    (novel_dir / "memory" / "records" / "ep-0008.json").write_bytes(b"\xff\xfe not utf-8")
    out = ok(kit, "--novel", novel_dir, "next")
    assert out.startswith("MODE: EXTRACT") and "UTF-8 로 읽을 수 없어 생략" in out
    failures = json.loads(
        (novel_dir / "memory" / ".failures" / "ep-0008.json").read_text(encoding="utf-8")
    )
    assert failures["attempts"] == 1


def test_pack_cap_applies_to_the_final_output(kit, novel_dir, no_mm):
    probe = ok(kit, "--novel", novel_dir, "next")
    for run_dir in run_dirs(novel_dir):
        shutil.rmtree(run_dir)
    cap = len(probe) - 600
    toml = novel_dir / "novel.toml"
    toml.write_text(
        toml.read_text(encoding="utf-8") + f"\n[pack]\nmax_chars = {cap}\n", encoding="utf-8"
    )
    out = ok(kit, "--novel", novel_dir, "next")
    if out.startswith("MODE: DRAFT"):
        assert len(out) <= cap
        assert f"- 합계: {len(out)}자 / 상한 {cap}자" in out
        assert "팩 상한으로 생략" in out
    else:
        assert out.startswith("MODE: ERROR") and run_dirs(novel_dir) == []


def test_install_refuses_reinstall_changes_and_foreign_uninstall(kit, tmp_path, no_mm):
    first = copy_sample(tmp_path / "misty")
    home = tmp_path / "hermes-home"
    ok(kit, "--novel", first, "install-hermes", "--hermes-home", home)
    assert "그대로" in ok(kit, "--novel", first, "install-hermes", "--hermes-home", home)
    wrapper = home / "scripts" / "novel-next-misty.sh"
    wrapper.write_text(wrapper.read_text(encoding="utf-8") + "# my edit\n", encoding="utf-8")
    kit_copy = home / "scripts" / "novel-kit" / "novel.py"
    kit_before = kit_copy.read_bytes()
    code, _, err = run(kit, "--novel", first, "install-hermes", "--hermes-home", home)
    assert (
        code == 1
        and "내용이 다른 파일" in err
        and "# my edit" in wrapper.read_text(encoding="utf-8")
    )
    assert kit_copy.read_bytes() == kit_before
    impostor = copy_sample(tmp_path / "impostor")
    code, _, err = run(
        kit, "--novel", impostor, "install-hermes", "--hermes-home", home, "--uninstall"
    )
    assert code == 1 and "다른 폴더" in err and wrapper.exists()
    code, _, err = run(
        kit, "--novel", first, "install-hermes", "--hermes-home", home, "--uninstall"
    )
    assert code == 1 and "바뀐 파일" in err
    ok(kit, "--novel", first, "install-hermes", "--hermes-home", home, "--force")
    assert "# my edit" not in wrapper.read_text(encoding="utf-8")
    ok(kit, "--novel", first, "install-hermes", "--hermes-home", home, "--uninstall")
    assert not wrapper.exists()


# ---------------------------------------------------------------------------
# Implementation review round 2 regressions
# ---------------------------------------------------------------------------


@pytest.mark.requires_symlinks
def test_init_never_writes_through_a_symlinked_kit_copy(kit, novel_dir, no_mm):
    bible = novel_dir / "bible.md"
    before = bible.read_bytes()
    (novel_dir / ".kit").mkdir()
    (novel_dir / ".kit" / "novel.py").symlink_to(bible)
    code, _, err = run(kit, "init", novel_dir, "--slug", "misty")
    assert code == 1 and "심볼릭 링크" in err
    assert bible.read_bytes() == before


@pytest.mark.requires_symlinks
def test_nested_symlink_under_index_is_refused(kit, novel_dir, tmp_path, with_mm):
    outside = tmp_path / "outside-config"
    outside.mkdir()
    home = novel_dir / ".index" / "home"
    home.mkdir(parents=True)
    (home / ".memtomem").symlink_to(outside, target_is_directory=True)
    with pytest.raises(kit.KitError, match="심볼릭 링크"):
        kit.MM(kit.Novel(novel_dir)).run(
            ["init", "--non-interactive", "--preset", "minimal", "--mcp", "skip"]
        )
    assert list(outside.iterdir()) == []


def test_interrupted_rebuild_is_never_accepted_as_current(kit, tmp_path, with_mm, monkeypatch):
    novel_dir = copy_sample(tmp_path / "misty")
    ok(kit, "--novel", novel_dir, "setup-index", "--profile", "minimal")
    novel = kit.Novel(novel_dir)
    (novel_dir / ".index" / "memtomem.db").unlink()
    real_run = kit.MM.run

    def fail_episodes(self, args, timeout=kit.MM_TIMEOUT_S):
        if args[:1] == ["index"] and args[1].endswith("episodes"):
            return subprocess.CompletedProcess(args, 1, "", "simulated failure")
        return real_run(self, args, timeout)

    monkeypatch.setattr(kit.MM, "run", fail_episodes)
    assert kit.ensure_index(novel, kit.fold(novel)).startswith("failed")
    assert (novel_dir / ".index" / "memtomem.db").is_file()
    assert not kit.index_current(novel, kit.fold(novel))
    monkeypatch.setattr(kit.MM, "run", real_run)
    assert kit.ensure_index(novel, kit.fold(novel)) == "current"
    assert chunk_rows(kit, novel_dir, "외투 안주머니", "/memory/episodes/")


def test_malformed_cache_bytes_converge_on_repair(kit, novel_dir, no_mm):
    ok(kit, "--novel", novel_dir, "repair")
    victim = novel_dir / "memory" / "episodes" / "ep-0003.md"
    expected = victim.read_bytes()
    victim.write_bytes(b"\xff\xfe broken")
    (novel_dir / "memory" / ".generation").write_bytes(b"\xff")
    report = kit.status_report(kit.Novel(novel_dir))
    assert not report["caches_current"]
    assert ok(kit, "--novel", novel_dir, "next").startswith("MODE: DRAFT")
    assert victim.read_bytes() == expected


def test_install_refuses_a_file_where_a_folder_is_needed(kit, tmp_path, no_mm):
    novel = copy_sample(tmp_path / "misty")
    home = tmp_path / "hermes-home"
    (home / "skills").mkdir(parents=True)
    (home / "skills" / "novel-desk").write_text("not a folder", encoding="utf-8")
    code, _, err = run(kit, "--novel", novel, "install-hermes", "--hermes-home", home)
    assert code == 1 and "모양과 맞지 않습니다" in err
    assert not (home / "scripts" / "novel-kit" / "novel.py").exists()
    assert not (home / "scripts" / "novel-next-misty.sh").exists()


def installed_tree(home: Path) -> dict[str, tuple[int, bytes]]:
    """Every installed file with its mode, the Hermes home itself written as HOME."""
    return {
        p.relative_to(home).as_posix(): (
            p.stat().st_mode & 0o777,
            p.read_bytes().replace(str(home).encode(), b"HOME"),
        )
        for p in sorted(home.rglob("*"))
        if p.is_file()
    }


@pytest.mark.parametrize("failing", ["third-file", "registry"])
def test_install_failure_says_what_was_written_and_the_same_command_finishes(
    kit, tmp_path, no_mm, monkeypatch, failing
):
    # Round 3: rolling back changed a replaced wrapper's mode and missed the registry step, so
    # the rollback was removed; a rerun of the same command is the recovery.
    novel = copy_sample(tmp_path / "misty")
    home = tmp_path / "hermes-home"
    real_bytes, real_text = kit.atomic_write_bytes, kit.atomic_write
    calls = {"n": 0}

    def flaky_bytes(path, data, mode=0o644):
        calls["n"] += 1
        if failing == "third-file" and calls["n"] == 3:
            raise OSError("simulated disk full")
        return real_bytes(path, data, mode)

    def flaky_text(path, text, mode=None):
        if failing == "registry" and path.name == "novel-registry.json":
            raise OSError("simulated disk full")
        return real_text(path, text, mode)

    monkeypatch.setattr(kit, "atomic_write_bytes", flaky_bytes)
    monkeypatch.setattr(kit, "atomic_write", flaky_text)
    code, _, err = run(kit, "--novel", novel, "install-hermes", "--hermes-home", home)
    assert code == 1 and "다시 실행" in err and "novel-kit/novel.py" in err
    assert not (home / "scripts" / "novel-registry.json").exists()
    monkeypatch.setattr(kit, "atomic_write_bytes", real_bytes)
    monkeypatch.setattr(kit, "atomic_write", real_text)
    ok(kit, "--novel", novel, "install-hermes", "--hermes-home", home)
    clean = tmp_path / "clean-home"
    ok(kit, "--novel", novel, "install-hermes", "--hermes-home", clean)
    assert installed_tree(home) == installed_tree(clean)
    assert installed_tree(home)["scripts/novel-next-misty.sh"][0] == 0o755


# ---------------------------------------------------------------------------
# Implementation review round 3 regressions
# ---------------------------------------------------------------------------


@pytest.mark.requires_symlinks
def test_symlinked_extract_folder_is_refused_before_the_skeleton_is_written(
    kit, novel_dir, no_mm, tmp_path
):
    (novel_dir / "memory" / "records" / "ep-0008.json").unlink()
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "ep-0008.json").write_text("precious", encoding="utf-8")
    work = novel_dir / "drafts" / ".work"
    work.mkdir(parents=True, exist_ok=True)
    (work / "extract").symlink_to(outside, target_is_directory=True)
    code, out, _ = run(kit, "--novel", novel_dir, "next")
    assert code == 0 and out.startswith("MODE: ERROR") and "심볼릭 링크" in out
    assert (outside / "ep-0008.json").read_text(encoding="utf-8") == "precious"


@pytest.mark.requires_symlinks
def test_symlinked_manuscript_is_refused_before_its_mode_changes(kit, novel_dir, no_mm, tmp_path):
    outside = tmp_path / "elsewhere.md"
    shutil.copyfile(novel_dir / "canon" / "ep-0008.md", outside)
    os.chmod(outside, 0o644)
    canon = novel_dir / "canon" / "ep-0008.md"
    canon.unlink()
    canon.symlink_to(outside)
    code, _, err = run(kit, "--novel", novel_dir, "repair")
    assert code == 1 and "심볼릭 링크" in err
    assert os.stat(outside).st_mode & 0o777 == 0o644


@pytest.mark.requires_symlinks
def test_symlinks_inside_old_trash_entries_do_not_block_the_novel(kit, novel_dir, no_mm, tmp_path):
    entry = novel_dir / "drafts" / ".trash" / "old-run"
    entry.mkdir(parents=True)
    (entry / "scene-1.md").symlink_to(tmp_path)
    out = ok(kit, "--novel", novel_dir, "next")
    assert out.startswith("MODE: DRAFT")


@pytest.mark.requires_symlinks
def test_symlinked_lock_file_is_refused(kit, novel_dir, no_mm, tmp_path):
    target = tmp_path / "lock-target"
    (novel_dir / ".novel.lock").symlink_to(target)
    code, _, err = run(kit, "--novel", novel_dir, "repair")
    assert code == 1 and "심볼릭 링크" in err
    assert not target.exists()


@pytest.mark.parametrize(
    "failure", [pytest.param("nested-symlink", marks=pytest.mark.requires_symlinks), "timeout"]
)
def test_search_falls_back_to_file_ranking_when_memtomem_cannot_run(
    kit, novel_dir, tmp_path, monkeypatch, failure
):
    monkeypatch.setenv("NOVEL_MM_COMMAND", json.dumps([sys.executable, "-c", "print('mm-ran')"]))
    novel = kit.Novel(novel_dir)
    result = kit.fold(novel)
    config = novel.index_home / ".memtomem" / "config.json"
    config.parent.mkdir(parents=True)
    config.write_text("{}", encoding="utf-8")
    novel.index_db.write_bytes(b"")
    stamp = {
        "generation": result.generation,
        "canon": {str(n): s for n, s in sorted(result.canon_sha.items())},
        "files": kit.indexed_files(novel, result),
    }
    novel.index_stamp.write_text(json.dumps(stamp), encoding="utf-8")
    assert kit.index_current(novel, result)
    if failure == "nested-symlink":
        (config.parent / "linked").symlink_to(tmp_path, target_is_directory=True)
    else:

        def hang(self, args, timeout=0):
            raise subprocess.TimeoutExpired(cmd="mm", timeout=1)

        monkeypatch.setattr(kit.MM, "run", hang)
    out = ok(kit, "--novel", novel_dir, "search", "은색 열쇠")
    assert "파일 순위 검색 결과" in out and "memtomem 검색 실패" in out
    assert "mm-ran" not in out and "### 1화" in out
    if failure == "nested-symlink":
        assert "심볼릭 링크" in out


def test_stale_index_attention_names_a_missing_mm_command(kit, novel_dir, no_mm):
    # Measured: with `mm` missing from the cron PATH the report said only "not current", and a
    # repair from a shell that has `mm` cleared it until the next approval.
    config = kit.Novel(novel_dir).index_home / ".memtomem" / "config.json"
    config.parent.mkdir(parents=True)
    config.write_text("{}", encoding="utf-8")
    out = ok(kit, "--novel", novel_dir, "status", "--attention")
    assert "색인이 최신이 아님" in out
    assert "memtomem 명령을 찾을 수 없음" in out and "mm_command" in out


@pytest.mark.requires_symlinks
def test_install_never_changes_a_linked_file_it_leaves_in_place(kit, tmp_path, no_mm):
    # Round 4: restoring modes in place followed a same-content link out of the Hermes home.
    novel = copy_sample(tmp_path / "misty")
    home = tmp_path / "hermes-home"
    ok(kit, "--novel", novel, "install-hermes", "--hermes-home", home)
    skill = home / "skills" / "novel-desk" / "SKILL.md"
    outside = tmp_path / "SKILL-elsewhere.md"
    outside.write_bytes(skill.read_bytes())
    os.chmod(outside, 0o600)
    skill.unlink()
    skill.symlink_to(outside)
    out = ok(kit, "--novel", novel, "install-hermes", "--hermes-home", home)
    assert f"그대로: {skill}" in out
    assert os.stat(outside).st_mode & 0o777 == 0o600 and skill.is_symlink()


# ---------------------------------------------------------------------------
# Post-commit review regressions
# ---------------------------------------------------------------------------


@pytest.mark.requires_symlinks
def test_init_refuses_a_linked_managed_folder_before_writing_anything(kit, tmp_path, no_mm):
    root = tmp_path / "harbor"
    outside = tmp_path / "outside"
    outside.mkdir()
    root.mkdir()
    (root / "memory").symlink_to(outside, target_is_directory=True)
    code, _, err = run(kit, "init", root, "--slug", "harbor")
    assert code == 1 and "심볼릭 링크" in err
    assert list(outside.iterdir()) == [] and not (root / "novel.toml").exists()


def test_install_refuses_a_registry_path_that_is_a_folder_before_writing(kit, tmp_path, no_mm):
    novel = copy_sample(tmp_path / "misty")
    home = tmp_path / "hermes-home"
    (home / "scripts" / "novel-registry.json").mkdir(parents=True)
    code, _, err = run(kit, "--novel", novel, "install-hermes", "--hermes-home", home)
    assert code == 1 and "novel-registry.json" in err and "하나도 바꾸지 않았습니다" in err
    assert not (home / "scripts" / "novel-kit").exists()
    assert not (home / "scripts" / "novel-next-misty.sh").exists()


def test_recall_keeps_the_fact_that_matched_not_just_the_first_four(kit, novel_dir, no_mm):
    # An old episode recalled for its seventh fact used to show only its first four facts.
    path = novel_dir / "memory" / "records" / "ep-0001.json"
    rec = json.loads(path.read_text(encoding="utf-8"))
    rec["facts"] += [
        {
            "text": f"등대 창고 선반 {i}번 칸에는 젖은 밧줄 뭉치가 놓여 있다.",
            "knowers": ["seoyeon"],
            "mode": "fact",
        }
        for i in range(1, 5)
    ]
    target = "지하 저장고 문에는 청동 물고기 모양의 손잡이가 달려 있다."
    rec["facts"].append({"text": target, "knowers": ["seoyeon"], "mode": "fact"})
    path.write_text(json.dumps(rec, ensure_ascii=False, indent=2), encoding="utf-8")
    next_md = "서연이 지하 저장고 문의 청동 물고기 손잡이를 다시 떠올린다.\n"
    (novel_dir / "next.md").write_text(next_md, encoding="utf-8")
    out = ok(kit, "--novel", novel_dir, "next")
    assert out.startswith("MODE: DRAFT")
    recall = out.split("=== 관련 과거 기록 ===", 1)[1].split("\n=== ", 1)[0]
    state = kit.fold(kit.Novel(novel_dir)).state
    line = kit.fact_line({"text": target, "knowers": ["seoyeon"], "mode": "fact"}, state)
    assert "### 1화" in recall and f"- {line}" in recall


# ---------------------------------------------------------------------------
# Fresh-eyes review regressions
# ---------------------------------------------------------------------------


def test_excerpt_candidates_follow_the_record_with_the_renderers_formatters(kit, novel_dir, no_mm):
    state = kit.fold(kit.Novel(novel_dir)).state
    rec = {
        "summary": "첫 문장이다. 둘째 문장이다",
        "logline": "한 줄 요약",
        "story_time": "밤",
        "facts": [{"text": "사실 하나", "knowers": ["seoyeon"], "mode": "claim"}],
        "cast": ["seoyeon"],
        "character_updates": {"seoyeon": {"location": "등대"}},
        "threads": [{"id": "t-key", "op": "advance", "note": "메모"}],
        "ending": "끝 문장이다.",
    }
    who = state.label("seoyeon")
    assert kit.excerpt_candidates(rec, state) == [
        "요약: 첫 문장이다.",
        "요약: 둘째 문장이다",
        "한 줄: 한 줄 요약",
        "이야기 속 시점: 밤",
        f"[{who}] 사실 하나 (주장)",
        f"등장: {who}",
        f"{who}: 위치 등대",
        f"진전 `t-key` {state.threads['t-key'].title} — 메모",
        "끝: 끝 문장이다.",
    ]
    novel = kit.Novel(novel_dir)
    for number, record in state.records.items():
        rendered = kit.render_episode(novel, number, record, state).splitlines()
        assert all(f"- {kit.fact_line(f, state)}" in rendered for f in record["facts"])


def test_file_search_quotes_who_knows_what_kind_and_the_summary_sentence(kit, novel_dir, no_mm):
    # A belief used to read as a plain fact, and a match in the summary showed nothing.
    state = kit.fold(kit.Novel(novel_dir)).state
    belief = next(f for f in state.records[5]["facts"] if f["mode"] == "belief")
    out = ok(kit, "--novel", novel_dir, "search", "필체 가계부")
    assert f"- {kit.fact_line(belief, state)}" in out and "(믿음)" in out
    sentence = next(s for s in kit.sentences(state.records[2]["summary"]) if "얼음찜질" in s)
    out = ok(kit, "--novel", novel_dir, "search", "얼음찜질", "--top-k", "1")
    assert out.count("### ") == 1 and "### 2화" in out and f"- 요약: {sentence}" in out


def test_desk_commands_survive_a_hermes_home_with_spaces(kit, tmp_path, no_mm):
    novel = copy_sample(tmp_path / "misty")
    home = tmp_path / "Hermes Home"
    ok(kit, "--novel", novel, "install-hermes", "--hermes-home", home)
    skill = (home / "skills" / "novel-desk" / "SKILL.md").read_text(encoding="utf-8")
    argv = shlex.split(re.search(r"`([^`]+ list)`", skill).group(1))
    assert argv[1:] == [str(home / "scripts" / "novel-kit" / "novel.py"), "list"]
    env = {k: v for k, v in os.environ.items() if k != "NOVEL_REGISTRY"}
    env["HERMES_HOME"] = str(home)
    done = subprocess.run(argv, env=env, capture_output=True, text=True, timeout=60)
    assert done.returncode == 0 and "misty" in done.stdout, done.stderr


# ---------------------------------------------------------------------------
# Round 8 regressions: excerpt candidates come from the record, budget goes by priority
# ---------------------------------------------------------------------------


def test_sentences_split_after_quotes_and_ellipses_but_not_decimals(kit):
    assert kit.sentences("서연은 “문을 닫아라.” 도윤은 열쇠를 숨겼다.") == [
        "서연은 “문을 닫아라.”",
        "도윤은 열쇠를 숨겼다.",
    ]
    assert kit.sentences("서연은 멈췄다… 도윤은 열쇠를 숨겼다.") == [
        "서연은 멈췄다…",
        "도윤은 열쇠를 숨겼다.",
    ]
    assert kit.sentences("물이 3.5미터 차올랐다.\n끝나지 않은 문장") == [
        "물이 3.5미터 차올랐다.",
        "끝나지 않은 문장",
    ]
    # Round 9: closers are recognised by Unicode category, not a hand-kept list.
    assert kit.sentences("He waited [quietly.] Then he left.") == [
        "He waited [quietly.]",
        "Then he left.",
    ]
    assert kit.sentences("그는 기다렸다【조용히.】 그녀가 열쇠를 숨겼다.") == [
        "그는 기다렸다【조용히.】",
        "그녀가 열쇠를 숨겼다.",
    ]


def test_a_multiline_fact_stays_one_attributed_item_everywhere(kit, novel_dir, no_mm):
    # Round 8: re-splitting rendered text into physical lines dropped [독자] and (믿음).
    path = novel_dir / "memory" / "records" / "ep-0001.json"
    rec = json.loads(path.read_text(encoding="utf-8"))
    text = "서연은 발신인이 누구인지 모른다.\n붉은 부엉이 암호는 만석이 보낸 것이다.\n도윤의 추측일 뿐이다."
    rec["facts"].append({"text": text, "knowers": ["reader"], "mode": "belief"})
    path.write_text(json.dumps(rec, ensure_ascii=False, indent=2), encoding="utf-8")
    line = (
        "[독자] 서연은 발신인이 누구인지 모른다. 붉은 부엉이 암호는 만석이 보낸 것이다. "
        "도윤의 추측일 뿐이다. (믿음)"
    )
    assert f"- {line}" in ok(kit, "--novel", novel_dir, "search", "붉은 부엉이 암호")
    (novel_dir / "next.md").write_text("붉은 부엉이 암호\n", encoding="utf-8")
    out = ok(kit, "--novel", novel_dir, "next")
    assert out.startswith("MODE: DRAFT")
    assert f"- {line}" in out.split("=== 관련 과거 기록 ===", 1)[1].split("\n=== ", 1)[0]
    cache = (novel_dir / "memory" / "episodes" / "ep-0001.md").read_text(encoding="utf-8")
    assert f"- {line}" in cache.splitlines()


def test_a_long_summary_cannot_push_out_the_first_querys_match_or_later_episodes(
    kit, novel_dir, no_mm
):
    # Round 8: rows clipped from the top in document order let a long summary evict the item
    # the first query picked, and every recalled episode after it.
    path = novel_dir / "memory" / "records" / "ep-0001.json"
    rec = json.loads(path.read_text(encoding="utf-8"))
    rec["summary"] = (
        "깊은 안개가 " + "등대와 선착장과 방파제를 차례로 덮고 " * 27 + "서연은 기다린다."
    )
    assert len(rec["summary"]) <= 600

    def long_fact(head):
        return {
            "text": (head + " " + "젖은 밧줄과 녹슨 경첩 소리가 이어진다 " * 10)[:196],
            "knowers": ["seoyeon"],
            "mode": "fact",
        }

    rec["facts"] = [long_fact("푸른 나비"), long_fact("흰 갈매기"), long_fact("청동 물고기")]
    # An open thread titled after the summary makes a query pick that long summary, so episode 1
    # would take most of the budget without its share.
    rec["threads"].append({"id": "t-fog", "op": "open", "title": "깊은 안개", "note": ""})
    path.write_text(json.dumps(rec, ensure_ascii=False, indent=2), encoding="utf-8")
    novel = kit.Novel(novel_dir)
    state = kit.fold(novel).state
    who = state.label("seoyeon")
    heading = f"### 1화 · {rec['title']}"
    excerpt = kit.recall_excerpt(
        state,
        1,
        ["청동 물고기", "깊은 안개", "푸른 나비", "흰 갈매기"],
        room=1200 // 3 - len(heading) - 1,
    )
    assert any(line.startswith(f"[{who}] 청동 물고기") for line in excerpt)
    (novel_dir / "next.md").write_text("청동 물고기\n", encoding="utf-8")
    out = ok(kit, "--novel", novel_dir, "next")
    recall = out.split("=== 관련 과거 기록 ===", 1)[1].split("\n=== ", 1)[0]
    assert f"- [{who}] 청동 물고기" in recall
    assert [n for n in (1, 2, 3) if f"### {n}화" in recall] == [1, 2, 3]
    assert len(recall.strip()) <= 1200
    # Each episode's block stays within its share, so one episode cannot crowd out another.
    blocks = [b for b in re.split(r"(?m)^(?=### )", recall.strip()) if b.strip()]
    assert len(blocks) == 3 and all(len(b.strip()) <= 1200 // 3 for b in blocks)
    # Round 9: cutting an item to fit dropped its mode or kept a prefix that missed the match.
    # Every quoted item is a whole candidate of its episode.
    whole = {n: set(kit.excerpt_candidates(state.records[n], state)) for n in (1, 2, 3)}
    episode = 0
    for row in recall.strip().splitlines():
        if row.startswith("### "):
            episode = int(row[4:].split("화", 1)[0])
        else:
            assert row[2:] in whole[episode], row


def test_a_small_recall_budget_shows_fewer_episodes_with_room_for_items(kit, novel_dir, no_mm):
    # Round 9: headings over their share were still appended, and clipping evicted later ones.
    with open(novel_dir / "novel.toml", "a", encoding="utf-8") as handle:
        handle.write("\n[pack.budget]\nrecall = 300\n")
    out = ok(kit, "--novel", novel_dir, "next")
    recall = out.split("=== 관련 과거 기록 ===", 1)[1].split("\n=== ", 1)[0].strip()
    assert recall.count("### ") == 1 and "\n- " in recall and len(recall) <= 300
    assert "예산 때문에 화 2개 생략" in out


# ---------------------------------------------------------------------------
# Public-artefact hygiene
# ---------------------------------------------------------------------------


def test_kit_files_carry_no_private_identifiers():
    # Shapes, not names: listing real identifiers here would publish them.
    forbidden = re.compile(
        r"/Users/|/home/[^/\s]+/|[A-Za-z]:\\Users\\|/private/tmp/|/var/folders/"
        r"|telegram:-?\d{4,}|[\w.+-]+@[\w-]+\.[a-z]{2,}"
    )
    offenders = []
    for path in KIT_DIR.rglob("*"):
        if path.is_file() and path.suffix in {".md", ".py", ".json", ".toml", ".txt"}:
            if forbidden.search(path.read_text(encoding="utf-8")):
                offenders.append(path.relative_to(KIT_DIR).as_posix())
    assert offenders == []


# ---------------------------------------------------------------------------
# Documentation is checked against the code it describes
# ---------------------------------------------------------------------------

# Flags `hermes cron create --help` printed on Hermes 0.21.5 (VALIDATION.md).
HERMES_CRON_CREATE_FLAGS = {
    "--name",
    "--deliver",
    "--failure-deliver",
    "--repeat",
    "--skill",
    "--script",
    "--no-agent",
    "--monitor-script",
    "--monitor-url",
    "--workdir",
    "--model",
    "--pin",
    "--provider",
    "--reasoning-effort",
    "--continuity",
    "--paused",
    "--paused-reason",
}


def doc_command_lines(text: str, program: str) -> list[str]:
    """Commands naming *program*: logical lines of ```bash blocks, then inline code spans.

    A backslash continuation or a quote left open joins the next physical line, as in a shell.
    """
    lines = []
    for block in re.findall(r"```bash\n(.*?)```", text, re.S):
        pending = ""
        for physical in block.splitlines():
            pending = f"{pending}\n{physical}" if pending else physical
            if pending.endswith("\\"):
                pending = pending[:-1]
                continue
            try:
                shlex.split(pending)
            except ValueError:  # an open quote: the command goes on
                continue
            if program in pending:
                lines.append(pending)
            pending = ""
        assert not pending, f"unterminated command in a bash block: {pending[:80]}"
    # A span holding only the program name is prose ("`novel.py` 는 …"), not a command.
    for span in re.findall(r"`([^`\n]+)`", text):
        if span.startswith((f"python3 {program} ", f"{program} ")):
            lines.append(span)
    return lines


def parse_novel_command(parser: argparse.ArgumentParser, line: str) -> argparse.Namespace | None:
    tokens = shlex.split(line.split("novel.py", 1)[1].replace("<", "x").replace(">", "x"))
    try:
        return parser.parse_args(tokens)
    except SystemExit:
        return None


def test_doc_command_lines_join_continuations_and_open_quotes():
    text = (
        "```bash\n"
        "python3 novel.py init ~/n \\\n  --slug n\n"
        'hermes cron create "0 8 * * *" "첫 줄\n둘째 줄" --name x\n'
        "```\n"
    )
    assert doc_command_lines(text, "novel.py") == ["python3 novel.py init ~/n \n  --slug n"]
    assert doc_command_lines(text, "hermes cron create") == [
        'hermes cron create "0 8 * * *" "첫 줄\n둘째 줄" --name x'
    ]


def test_readme_novel_commands_parse_with_the_real_cli(kit, capsys):
    parser = kit.build_parser()
    # Negative controls: the check must reject what argparse rejects.
    for wrong in (
        "python3 novel.py init ~/n --title t",
        "python3 novel.py --novel x setup-index --profile nonsense",
        "python3 novel.py --novel x aprove 13",
        "python3 novel.py --novel x approve",
    ):
        assert parse_novel_command(parser, wrong) is None, wrong
    text = (KIT_DIR / "README.md").read_text(encoding="utf-8")
    lines = doc_command_lines(text, "novel.py")
    assert len(lines) >= 10
    seen = set()
    for line in lines:
        args = parse_novel_command(parser, line)
        assert args is not None, line
        seen.add(args.command)
    capsys.readouterr()
    assert {"init", "setup-index", "install-hermes", "next", "approve", "discard", "status"} <= seen


def test_readme_hermes_cron_flags_exist_in_the_measured_cli():
    text = (KIT_DIR / "README.md").read_text(encoding="utf-8")
    lines = [line for line in doc_command_lines(text, "hermes cron create")]
    assert len(lines) >= 3
    for line in lines:
        flags = {
            t for t in shlex.split(line.replace("<", "x").replace(">", "x")) if t.startswith("--")
        }
        assert flags <= HERMES_CRON_CREATE_FLAGS, (line, flags - HERMES_CRON_CREATE_FLAGS)


def test_kit_docs_links_resolve_even_before_staging(monkeypatch):
    pages = [
        KIT_DIR / "README.md",
        KIT_DIR / "VALIDATION.md",
        ROOT / "examples" / "workflows" / "README.md",
    ]
    monkeypatch.setattr(docs_guards, "_tracked_markdown", lambda: pages)
    docs_guards.TestInternalDocLinksResolve().test_links_and_anchors_resolve()


def test_documented_manifest_command_reproduces_the_committed_manifest(tmp_path):
    text = (KIT_DIR / "VALIDATION.md").read_text(encoding="utf-8")
    blocks = re.findall(r"```python\n(.*?)```", text, re.S)
    assert len(blocks) == 1
    copy = tmp_path / "examples" / "serial-novel"
    shutil.copytree(KIT_DIR, copy, ignore=shutil.ignore_patterns("__pycache__"))
    (copy / "manifest.json").unlink()
    subprocess.run([sys.executable, "-c", blocks[0]], cwd=tmp_path, check=True)
    assert (copy / "manifest.json").read_bytes() == (KIT_DIR / "manifest.json").read_bytes()
