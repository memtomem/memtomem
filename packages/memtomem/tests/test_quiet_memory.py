"""Quiet memory, the opt-in part of the Claude Code automation plugin.

Hooks run as child processes with a scratch home and plugin data directory. ``compat.json`` is
seeded with "no mm", so the developer's own ``mm`` and store are never touched.
"""

from __future__ import annotations

import importlib.util
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import ModuleType

import pytest

from memtomem import privacy

_ROOT = Path(__file__).resolve().parents[3]
_PLUGIN = _ROOT / "packages/memtomem-claude-automation-plugin"
_DISPATCHER = _PLUGIN / "bin/hook_dispatch.py"
_MODULE = _PLUGIN / "bin/quiet_memory.py"

_CODE = 'def parse_header(raw_bytes):\n    return raw_bytes.decode("latin-1").split(":")\n'
_SUBJECT = "fix: decode headers as latin-1"
_BODY = "Decoding as UTF-8 crashed parse_header, because old servers send other bytes."
_ASK = "parse_header in http_header.py returns the wrong text for accented names"
_ASK_MANY = "header_table and parse_header and raw_bytes in src/http_header.py"


def _load() -> ModuleType:
    spec = importlib.util.spec_from_file_location("quiet_memory_under_test", _MODULE)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


qm = _load()


# The real dispatcher, with a recall deadline that a slow machine cannot reach. The deadline has
# its own tests, which do not measure time.
_LAUNCH = f"""
import runpy, sys
sys.path.insert(0, {str(_PLUGIN / "bin")!r})
import quiet_memory
quiet_memory.RECALL_DEADLINE_S = 600.0
sys.argv = [{str(_DISPATCHER)!r}, sys.argv[1]]
runpy.run_path(sys.argv[0], run_name="__main__")
"""


class Sandbox:
    def __init__(self, root: Path) -> None:
        self.home, self.data, self.repo = root / "home", root / "data", root / "repo"
        for path in (self.home, self.data, self.repo):
            path.mkdir()
        (self.data / "compat.json").write_text(
            json.dumps({"checked": True, "executable": None, "version": None}), encoding="utf-8"
        )
        self.env = {
            k: v
            for k, v in os.environ.items()
            if not k.startswith(("GIT_", "CLAUDE_", "MEMTOMEM_"))
        }
        self.env.update(
            HOME=str(self.home),
            USERPROFILE=str(self.home),
            CLAUDE_PLUGIN_DATA=str(self.data),
            CLAUDE_PLUGIN_OPTION_QUIET_MEMORY="true",
            GIT_CONFIG_GLOBAL=os.devnull,
            GIT_CONFIG_NOSYSTEM="1",
        )
        self.git("init", "-q")

    def git(self, *args: str, cwd: Path | None = None) -> str:
        return subprocess.run(
            ["git", "-c", "user.name=T", "-c", "user.email=t@example.invalid", *args],
            cwd=cwd or self.repo,
            env=self.env,
            check=True,
            capture_output=True,
            text=True,
        ).stdout.strip()

    def commit(self, path: str, text: str, *message: str, cwd: Path | None = None) -> str:
        target = (cwd or self.repo) / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text, encoding="utf-8")
        self.git("add", ".", cwd=cwd)
        flags = [part for paragraph in message for part in ("-m", paragraph)]
        self.git("commit", "-q", *flags, cwd=cwd)
        return self.git("rev-parse", "HEAD", cwd=cwd)

    def hook(self, event: str, session: str = "s1", **fields: object) -> dict:
        """Run one hook. It must always exit 0 with nothing on stderr."""
        payload = {
            "hook_event_name": event,
            "session_id": session,
            "cwd": str(self.repo),
            **fields,
        }
        done = subprocess.run(
            [sys.executable, "-c", _LAUNCH, event],
            input=json.dumps(payload).encode(),
            env=self.env,
            cwd=self.repo,
            capture_output=True,
            check=False,
            timeout=120,
        )
        assert (done.returncode, done.stderr) == (0, b""), done.stderr
        return json.loads(done.stdout.decode("utf-8")) if done.stdout else {}

    def committed(self, session: str = "s1", command: str = "git commit -m x", **fields) -> dict:
        return self.hook(
            "PostToolUse", session, tool_name="Bash", tool_input={"command": command}, **fields
        )

    def ask(self, prompt: str = _ASK, session: str = "s2") -> str:
        out = self.hook("UserPromptSubmit", session, prompt=prompt)
        return out.get("hookSpecificOutput", {}).get("additionalContext", "")

    def run(self, *args: str, session: str = "s1") -> str:
        done = subprocess.run(
            [sys.executable, str(_MODULE), "--data", str(self.data), "--session", session, *args],
            env=self.env,
            cwd=self.repo,
            capture_output=True,
            check=False,
            timeout=120,
        )
        assert (done.returncode, done.stderr) == (0, b""), done.stderr
        return done.stdout.decode("utf-8")

    def files(self) -> list[Path]:
        return sorted((self.home / ".memtomem/memories").glob("auto/*/*.md"))

    def index(self) -> Path:
        (path,) = (self.data / "quiet/index").glob("*.sqlite")
        return path

    def log(self) -> str:
        path = self.data / "hook.log"
        return path.read_text(encoding="utf-8") if path.exists() else ""


@pytest.fixture
def box(tmp_path: Path) -> Sandbox:
    return Sandbox(tmp_path)


@pytest.fixture
def saved(box: Sandbox) -> Sandbox:
    box.sha = box.commit("src/http_header.py", _CODE, _SUBJECT, _BODY)  # type: ignore[attr-defined]
    assert "saved a fix" in box.committed()["systemMessage"]
    return box


# -- the switch ------------------------------------------------------------------------------


def test_the_switch_is_a_plugin_option_that_starts_off() -> None:
    manifest = json.loads((_PLUGIN / ".claude-plugin/plugin.json").read_text(encoding="utf-8"))
    option = manifest["userConfig"]["quiet_memory"]
    assert option["type"] == "boolean"
    assert option["default"] is False
    assert "required" not in option


@pytest.mark.parametrize("value", [None, "", "false", "0"])
def test_off_saves_and_shows_nothing(box: Sandbox, value: str | None) -> None:
    del box.env["CLAUDE_PLUGIN_OPTION_QUIET_MEMORY"]
    if value is not None:
        box.env["CLAUDE_PLUGIN_OPTION_QUIET_MEMORY"] = value
    box.commit("src/http_header.py", _CODE, _SUBJECT, _BODY)
    assert box.committed() == {}
    # The new hook leaves no trace at all while the option is off, not even a log line.
    assert box.log() == ""
    box.hook("UserPromptSubmit", prompt="From now on always use uv to run things here.")
    assert "skipped UserPromptSubmit: compatible mm" in box.log()
    box.hook("Stop", last_assistant_message="The root cause was a stale lock in `take_lock`.")
    assert box.files() == []
    assert not (box.data / "quiet").exists()


def test_shell_hooks_start_only_for_git_and_cover_windows() -> None:
    rules = json.loads((_PLUGIN / "hooks/hooks.json").read_text(encoding="utf-8"))["hooks"]
    found = {rule["matcher"]: rule["hooks"] for rule in rules["PostToolUse"]}
    assert set(found) == {"Write|Edit", "Bash", "PowerShell"}
    for shell in ("Bash", "PowerShell"):
        assert [handler["if"] for handler in found[shell]] == [f"{shell}(git *)"]


# -- secrets ---------------------------------------------------------------------------------


def test_secret_patterns_are_the_ones_privacy_uses() -> None:
    # The web token rule needs Python 3.11; its other published form means the same.
    expected = tuple(
        privacy._JWT_RULE_JS if pattern == privacy._JWT_RULE else pattern
        for pattern in privacy.DEFAULT_PATTERNS
    )
    assert privacy._JWT_RULE_JS in expected
    assert qm.SECRET_PATTERNS == expected


def _fake_token() -> str:
    return "gh" + "p_" + "A1b2" * 9


@pytest.mark.parametrize(
    ("text", "secret"),
    [
        (_fake_token(), True),
        ("ey" + "JhbGciOiJI." + "abcdefgh12." + "ijklmnop34", True),
        ("password = hunter2", True),
        ("the header is decoded as latin-1", False),
        ("ey" + "Jhb.short.x", False),
    ],
)
def test_secret_check_agrees_with_privacy(text: str, secret: bool) -> None:
    assert qm.has_secret(text) is secret
    assert bool(privacy.scan(text)) is secret


@pytest.mark.parametrize("where", ["body", "added line", "removed line"])
def test_a_commit_with_a_secret_saves_nothing(box: Sandbox, where: str) -> None:
    token = _fake_token()
    code, body = _CODE, _BODY
    if where == "body":
        body += f" The test used {token}."
    else:
        code += f'KEY = "{token}"\n'
    if where == "removed line":
        box.commit("src/http_header.py", code, "start the project")
        code = _CODE
    box.commit("src/http_header.py", code, _SUBJECT, body)
    assert box.committed() == {}
    assert box.files() == []
    assert "save skipped" in box.log()
    for path in [p for p in box.data.rglob("*") if p.is_file()]:
        assert token.encode() not in path.read_bytes(), path


def test_messages_with_a_secret_save_nothing(box: Sandbox) -> None:
    token = _fake_token()
    box.hook("UserPromptSubmit", prompt=f"Always push with uv. The token is {token}")
    box.hook("Stop", last_assistant_message=f"The cause was `old_token`. It was {token}.")
    assert box.files() == []
    assert box.log().count("save skipped") == 2
    assert token not in box.log()


# -- capture ---------------------------------------------------------------------------------


def test_a_commit_becomes_one_readable_file(saved: Sandbox) -> None:
    (path,) = saved.files()
    meta, text = qm.parse_memory(path.read_text(encoding="utf-8"))
    assert text == f"{_SUBJECT}. {_BODY}"
    assert meta["source"] == saved.sha  # type: ignore[attr-defined]
    assert meta["files"] == ["src/http_header.py"]
    assert meta["names"] == ["parse_header", "raw_bytes"]
    assert len(meta["lines"]) == 2
    if os.name != "nt":
        assert path.stat().st_mode & 0o077 == 0
    # Nothing is written to the user's repository, and a second look saves nothing twice.
    assert saved.git("status", "--porcelain", "--ignored") == ""
    assert saved.committed() == {}
    assert saved.committed(session="s9") == {}
    assert len(saved.files()) == 1


@pytest.mark.parametrize(
    "subject",
    [
        "Merge branch 'main' into fix-lock",
        "chore(deps): bump urllib3 to fix a crash",
        "fix typo in the header parser",
        "wip fix",
        "add header parser",
    ],
)
def test_commits_without_a_decision_are_left_out(box: Sandbox, subject: str) -> None:
    box.commit("src/http_header.py", _CODE, subject)
    assert box.committed() == {}
    assert box.files() == []


def test_a_command_that_made_no_commit_saves_nothing(box: Sandbox) -> None:
    box.env["GIT_COMMITTER_DATE"] = "2020-01-01T00:00:00Z"
    box.commit("src/http_header.py", _CODE, _SUBJECT, _BODY)
    # The newest commit is old, so this `git commit` failed or was a dry run.
    assert box.committed(command="git commit --dry-run") == {}
    assert box.files() == []


def test_commit_in_another_directory_belongs_to_that_project(box: Sandbox, tmp_path: Path) -> None:
    other = tmp_path / "other repo"
    other.mkdir()
    box.git("init", "-q", cwd=other)
    box.commit("a.py", _CODE, _SUBJECT, _BODY, cwd=other)
    box.committed(command=f'git -C "{other}" commit -m x')
    (path,) = box.files()
    assert path.parent.name.startswith("other-repo-")


def test_amending_replaces_the_memory(saved: Sandbox) -> None:
    saved.git("commit", "-q", "--amend", "-m", "fix: decode headers as cp1252 instead of latin-1")
    saved.committed(command="git commit --amend -m x")
    (path,) = saved.files()
    assert "cp1252" in path.read_text(encoding="utf-8")


def test_linked_worktree_shares_the_project_and_a_forged_one_does_not(
    saved: Sandbox, tmp_path: Path
) -> None:
    linked = tmp_path / "linked"
    saved.git("worktree", "add", "-q", str(linked))
    main = os.path.realpath(saved.repo)
    assert qm.find_project(str(linked))[:2] == (os.path.realpath(linked), main)
    (linked / "deep").mkdir()
    assert qm.find_project(str(linked / "deep"))[1] == main
    # The same .git file elsewhere: the main repository does not list that folder.
    forged = tmp_path / "forged"
    forged.mkdir()
    shutil.copy(linked / ".git", forged / ".git")
    assert qm.find_project(str(forged))[1] == os.path.realpath(forged)


@pytest.mark.parametrize(
    "text",
    [
        "The root cause was a stale lock in `take_lock`.",
        "We decided to keep `retry_limit` at 3 so that shutdown stays short.",
        "원인은 `take_lock`이 잠금을 풀지 않은 것이었습니다.",
        "재시도 횟수는 `retry_limit`으로 제한하기로 했습니다.",
    ],
)
def test_conclusions_are_saved(box: Sandbox, text: str) -> None:
    box.hook("Stop", last_assistant_message=f"I ran the tests.\n\n{text}\n\nAll done.")
    (path,) = box.files()
    assert qm.parse_memory(path.read_text(encoding="utf-8"))[1] == text


@pytest.mark.parametrize(
    "text",
    [
        "I updated `take_lock` and the tests pass.",
        "The root cause might be a stale lock in `take_lock`.",
        "The root cause was a bad cable.",
        "Was the root cause in `take_lock`? The cause was `take_lock`, right?",
        "```\nThe root cause was `take_lock`.\n```",
        "아마 원인은 `take_lock`인 것 같습니다.",
    ],
)
def test_other_assistant_text_is_not_saved(box: Sandbox, text: str) -> None:
    assert box.hook("Stop", last_assistant_message=text) == {}
    assert box.files() == []


@pytest.mark.parametrize(
    ("prompt", "kept"),
    [
        ("앞으로는 커밋 메시지를 영어로 써줘. 그리고 테스트 돌려줘", "앞으로는 커밋 메시지를 영어로 써줘."),
        ("Always run the linter before a commit. Now fix it.", "Always run the linter before a commit."),
        ("Never push to main directly.", "Never push to main directly."),
        ("Never mind, use the old one.", None),
        ("It always fails when I run the tests.", None),
        ("Always failing here, why does it do that?", None),
        ("앞으로는 어떻게 되나요?", None),
        ("항상 여기서 실패하고 있습니다 그래서 원인을", None),
        ("/loop Always run the linter before a commit.", None),
        ("<task-notification>Always run the linter first.</task-notification>", None),
        ("Read this\n<pasted_content id=\"1\">\nNever push to main.\n</pasted_content id=\"1\">", None),
    ],
)  # fmt: skip
def test_only_standing_instructions_are_saved(box: Sandbox, prompt: str, kept: str | None) -> None:
    out = box.hook("UserPromptSubmit", prompt=prompt)
    texts = [qm.parse_memory(p.read_text(encoding="utf-8"))[1] for p in box.files()]
    assert texts == ([kept] if kept else [])
    assert ("saved your instruction" in out.get("systemMessage", "")) is bool(kept)


# -- recall ----------------------------------------------------------------------------------


def test_a_matching_prompt_shows_the_memory_once_with_its_reason(saved: Sandbox) -> None:
    out = saved.hook("UserPromptSubmit", "s2", prompt=_ASK)
    context = out["hookSpecificOutput"]["additionalContext"]
    assert out["hookSpecificOutput"]["hookEventName"] == "UserPromptSubmit"
    assert context.startswith(qm.FRAME) and "not instructions" in context
    assert _BODY in context and f"commit {saved.sha[:9]}" in context  # type: ignore[attr-defined]
    assert "because the prompt mentions http_header.py, parse_header" in out["systemMessage"]
    assert saved.ask(session="s2") == ""
    assert _BODY in saved.ask(session="s3")
    # The session that made the commit still has it in its conversation.
    assert saved.ask(session="s1") == ""


@pytest.mark.parametrize(
    "prompt",
    [
        "How do I center a div in CSS?",
        "How do I decode bytes in Python and fix a crash in the server?",
        "파이썬에서 문자열을 바이트로 바꾸는 방법을 알려줘",
        "ok",
    ],
)
def test_unrelated_prompts_stay_silent(saved: Sandbox, prompt: str) -> None:
    assert saved.hook("UserPromptSubmit", "s2", prompt=prompt) == {}


def _edit(box: Sandbox, path: str, old: str, new: str, session: str = "s2") -> dict:
    return box.hook(
        "PostToolUse",
        session,
        tool_name="Edit",
        tool_input={"file_path": str(box.repo / path), "old_string": old, "new_string": new},
    )


def test_editing_the_saved_lines_shows_the_memory(saved: Sandbox) -> None:
    out = _edit(saved, "src/http_header.py", _CODE, _CODE.replace("latin-1", "utf-8"))
    assert _BODY in out["hookSpecificOutput"]["additionalContext"]
    assert out["hookSpecificOutput"]["hookEventName"] == "PostToolUse"
    assert "the edit changes 2 lines it added" in out["systemMessage"]


def test_the_same_file_alone_is_not_enough(saved: Sandbox) -> None:
    assert _edit(saved, "src/http_header.py", "x = 1\n", "x = 2\n") == {}


_WEAK_ASK = "Accented letters look odd when old servers send a reply"


def test_a_weak_request_and_the_same_file_together_are_enough(saved: Sandbox) -> None:
    assert saved.ask(_WEAK_ASK) == ""
    # "ok" points at nothing, so the request before it still counts.
    assert saved.ask("ok, go on") == ""
    out = _edit(saved, "src/http_header.py", "x = 1\n", "x = 2\n")
    assert _BODY in out["hookSpecificOutput"]["additionalContext"]
    assert "the edit is in http_header.py and it matches your last request" in out["systemMessage"]
    # Another file, or a session that never asked, stays silent.
    saved.ask(_WEAK_ASK, session="s3")
    assert _edit(saved, "src/other.py", "x = 1\n", "x = 2\n", session="s3") == {}
    assert _edit(saved, "src/http_header.py", "x = 1\n", "x = 2\n", session="s4") == {}


def test_the_session_keeps_ids_and_no_words_of_the_prompt(saved: Sandbox) -> None:
    saved.ask(_WEAK_ASK)
    state = saved.data / "quiet/sessions/s2/last-prompt"
    assert json.loads(state.read_text(encoding="utf-8")) == {
        f"commit-{saved.sha[:16]}": 1.0  # type: ignore[attr-defined]
    }
    saved.ask(f"{_WEAK_ASK}\npassword = hunter2")
    assert not state.exists()
    assert _edit(saved, "src/http_header.py", "x = 1\n", "x = 2\n") == {}


def _store(root: Path, *notes: dict):  # type: ignore[no-untyped-def]
    """A store whose files are written, and so indexed, in the order given."""
    store = qm.open_store(root / "notes")
    for number, note in enumerate(notes):
        meta = {"from": "commit", "source": f"{number:040x}", **note}
        text = meta.pop("text")
        store.save(f"commit-{number}", meta, text)
    return store


def _day(number: int) -> str:
    return f"2026-01-{number:02d}T00:00:00Z"


def test_of_two_equal_notes_the_newer_change_comes_first(tmp_path: Path) -> None:
    text = "Make frob_table skip widget_map rows."
    store = _store(tmp_path, {"text": text, "created": _day(9)}, {"text": text, "created": _day(2)})
    found = qm.recall(store, prompt="frob_table and widget_map")
    assert [item.memory_id for item in found] == ["commit-0", "commit-1"]


def test_the_first_line_of_a_prompt_weighs_more_than_the_rest(tmp_path: Path) -> None:
    store = _store(
        tmp_path,
        {"text": "Quokka zebra lantern", "created": _day(1)},
        {"text": "Walrus pelican trombone", "created": _day(2)},
    )
    found = qm.recall(store, prompt="quokka zebra lantern\n\nwalrus pelican trombone")
    assert found[0].memory_id == "commit-0"


def test_a_line_counts_for_the_last_change_that_added_it(tmp_path: Path) -> None:
    lines = [f"value_{n} = compute_total(first_{n}, second_{n})" for n in range(4)]
    marks = [qm._fingerprint(line) for line in lines]
    store = _store(
        tmp_path,
        {"text": "The later note", "created": _day(9), "lines": marks, "files": ["a.py"]},
        {"text": "The earlier note", "created": _day(1), "lines": marks, "files": ["a.py"]},
    )
    found = qm.recall(store, edit={"path": "a.py", "old": "\n".join(lines), "new": ""})
    assert [item.text for item in found] == ["The later note"]


def test_each_later_change_to_the_file_makes_an_older_note_less_likely(tmp_path: Path) -> None:
    notes = [{"text": f"Note {n}", "created": _day(n + 1), "files": ["a.py"]} for n in range(12)]
    store = _store(tmp_path, *notes)
    edit = {"path": "a.py", "old": "x = 1", "new": "x = 2"}
    pointed = {"commit-0": 0.6, "commit-11": 0.6}
    found = qm.recall(store, edit=edit, pointed=pointed)
    assert [item.memory_id for item in found] == ["commit-11"]


def test_a_request_passed_as_text_counts_like_the_remembered_one(tmp_path: Path) -> None:
    store = _store(tmp_path, {"text": "Quokka zebra lantern", "files": ["a.py"]})
    kept: dict = {}
    edit = {"path": "a.py", "old": "x = 1", "new": "x = 2"}
    qm.recall(store, prompt="the quokka zebra", keep=kept.update)
    assert kept == {"commit-0": 1.0}
    direct = qm.recall(store, prompt="the quokka zebra", edit=edit)
    assert direct == qm.recall(store, edit=edit, pointed=kept) != []
    assert qm.recall(store, edit=edit) == []


@pytest.mark.parametrize(
    ("text", "paths"),
    [
        ("call math.ceil and this.props, not node.js", []),
        ("see widget_map.py, ./docs/a.md and src/run.weird", ["widget_map.py", "docs/a.md", "src/run.weird"]),
        ("e.g. foo.bar at example.com", []),
    ],
)  # fmt: skip
def test_only_file_names_count_as_files(text: str, paths: list[str]) -> None:
    assert qm._paths_in(text) == paths


def test_a_rewritten_file_counts_only_the_lines_it_drops(saved: Sandbox) -> None:
    def write(content: str, session: str) -> dict:
        return saved.hook(
            "PostToolUse",
            session,
            tool_name="Write",
            tool_input={"file_path": str(saved.repo / "src/http_header.py"), "content": content},
            tool_response={"originalFile": _CODE},
        )

    assert "2 lines it added" in write("pass\n", "s2")["systemMessage"]
    assert write(_CODE + "pass\n", "s3") == {}


def _many(box: Sandbox, count: int, text: str = "") -> None:
    store = qm.open_store(box.home / "scratch")
    for number in range(count):
        meta = {"from": "commit", "source": f"{number:040x}", "files": ["src/http_header.py"]}
        store.save(
            f"commit-{number:016x}", meta, text or f"{_ASK_MANY}, fact {number} " + "x " * 120
        )
    store.close()
    name = qm.project_name(os.path.realpath(box.repo))
    target = box.home / ".memtomem/memories/auto" / name
    target.parent.mkdir(parents=True, exist_ok=True)
    shutil.move(box.home / "scratch", target)


def test_one_event_shows_at_most_three_within_the_limit(box: Sandbox) -> None:
    _many(box, 6, f"{_ASK_MANY} keep <b>bytes</b>.")
    context = box.ask(_ASK_MANY)
    assert context.count("\n- ") == 3 == qm.MAX_SURFACED
    assert len(context) <= qm.MAX_CONTEXT_CHARS == 500
    assert "<" not in context.replace(qm.FRAME, "")


def test_a_second_prompt_moves_on_to_what_was_not_shown(box: Sandbox) -> None:
    _many(box, 6, f"{_ASK_MANY}.")
    first, second = box.ask(_ASK_MANY), box.ask(_ASK_MANY)
    assert first.count("\n- ") == second.count("\n- ") == 3
    assert len(list((box.data / "quiet/sessions/s2").glob("*.json"))) == 6


def test_long_memories_are_cut_to_the_limit(box: Sandbox) -> None:
    _many(box, 6)
    context = box.ask(_ASK_MANY)
    assert 300 < len(context) <= 500
    # Only what was really shown counts as shown.
    records = list((box.data / "quiet/sessions/s2").glob("*.json"))
    assert len(records) == context.count("\n- ")


def test_a_note_is_left_out_rather_than_cut_to_a_scrap(box: Sandbox) -> None:
    _many(box, 6, f"{_ASK_MANY} ".ljust(176, "x"))
    notes = box.ask(_ASK_MANY).split("\n- ")[1:]
    assert len(notes) == 2 and all("…" not in note for note in notes)


def test_parallel_hooks_show_a_memory_once(saved: Sandbox) -> None:
    with ThreadPoolExecutor(8) as pool:
        answers = list(pool.map(lambda _: saved.ask(session="s2"), range(8)))
    assert sum(_BODY in answer for answer in answers) == 1


def test_two_hooks_that_both_saw_nothing_shown_do_not_both_show(
    saved: Sandbox, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("HOME", str(saved.home))
    monkeypatch.setenv("USERPROFILE", str(saved.home))
    # The race the parallel test cannot be sure to hit: neither hook sees the other's record.
    monkeypatch.setattr(qm.Session, "seen", lambda self: set())
    monkeypatch.setattr(qm, "RECALL_DEADLINE_S", 5.0)
    payload = {"session_id": "s2", "cwd": str(saved.repo), "prompt": _ASK}
    answers = [
        qm.handle("UserPromptSubmit", payload, str(saved.data), lambda message: None)[0]
        for _ in range(2)
    ]
    assert _BODY in answers[0]
    assert answers[1] == ""


def test_an_edited_or_deleted_file_never_comes_back_in_its_old_form(saved: Sandbox) -> None:
    (path,) = saved.files()
    before = path.stat()
    raw = path.read_text(encoding="utf-8")
    # Same size and time, so only the content can tell. In place, so the folder looks the same.
    path.write_text(raw.replace("latin-1", "latin-9"), encoding="utf-8")
    os.utime(path, ns=(before.st_atime_ns, before.st_mtime_ns))
    first, second = saved.ask(session="s2"), saved.ask(session="s3")
    assert "latin-1" not in first + second
    assert "latin-9" in second
    path.unlink()
    assert saved.ask(session="s4") == ""


def test_an_edited_note_must_match_again_to_be_shown(saved: Sandbox) -> None:
    (path,) = saved.files()
    path.write_text("Call the bank on Monday.\n", encoding="utf-8")
    assert saved.ask() == ""


def test_a_forgotten_note_leaves_nothing_in_the_index(tmp_path: Path) -> None:
    text = "Make frob_table skip widget_map rows."
    folder = tmp_path / "notes"
    folder.mkdir()
    # Odd front matter written by hand: a name with a line break and one with a space.
    odd = '---\nnames: ["odd\\nname", "two words"]\n---\n'
    for name in ("a", "b"):
        (folder / f"{name}.md").write_text(f"{odd}{text}\n", encoding="utf-8")
    store = qm.open_store(folder)
    assert len(qm.recall(store, prompt="frob_table and widget_map")) == 2
    (folder / "a.md").write_text("Something else entirely\n", encoding="utf-8")
    (folder / "b.md").unlink()
    store.sync()
    assert qm.recall(store, prompt="frob_table and widget_map") == []
    db = store._connect()
    (kept,) = (row[0] for row in db.execute("SELECT id FROM memory"))
    held = {i for (ids,) in db.execute("SELECT ids FROM posts") for i in qm.array("I", ids)}
    assert held == {kept}
    assert db.execute("SELECT id FROM held").fetchall() == [(kept,)]


def test_notes_are_found_before_and_after_their_terms_are_folded_in(tmp_path: Path) -> None:
    texts = {"text": "Make frob_table skip widget_map rows."}
    store = _store(tmp_path, texts, texts, texts)
    ask = "frob_table and widget_map"

    def fresh() -> int:
        return store._connect().execute("SELECT count(*) FROM fresh").fetchone()[0]

    before = qm.recall(store, prompt=ask)
    assert (len(before), fresh()) == (3, 3)
    store.sync()
    assert (qm.recall(store, prompt=ask), fresh()) == (before, 0)
    # One more: the lists of both kinds count together. Then it goes again without a trace.
    store.save("commit-9", {"created": _day(1)}, texts["text"])
    scores = {item.score for item in qm.recall(store, prompt=ask)}
    assert fresh() == 1 and len(scores) == 1 and scores != {before[0].score}
    (tmp_path / "notes/commit-9.md").unlink()
    store.sync(limit=40)
    assert (qm.recall(store, prompt=ask), fresh()) == (before, 0)


def test_a_term_that_too_many_notes_share_finds_none(tmp_path: Path) -> None:
    texts = {"text": "Make frob_table skip widget_map rows."}
    store = _store(tmp_path, *[texts] * 12)
    store.sync()
    assert qm.recall(store, prompt="frob_table and widget_map") != []
    store.save("commit-99", {}, texts["text"])  # the thirteenth, not yet folded in
    assert qm.recall(store, prompt="frob_table and widget_map") == []


def test_a_note_written_by_hand_is_found(saved: Sandbox) -> None:
    folder = saved.files()[0].parent
    (folder / "mine.md").write_text(
        "Use frob_table for joins in widget_map.py.\n", encoding="utf-8"
    )
    assert "Use frob_table" in saved.ask("why is frob_table used in widget_map.py?")


def test_agent_reports_get_no_notes(saved: Sandbox) -> None:
    assert saved.ask(f"<task-notification>{_ASK}</task-notification>") == ""
    assert saved.ask(f"/review {_ASK}") != ""


# -- failures --------------------------------------------------------------------------------


def _wait_for(check, timeout: float = 60.0):  # type: ignore[no-untyped-def]
    until = time.monotonic() + timeout
    while time.monotonic() < until:
        value = check()
        if value:
            return value
        time.sleep(0.1)
    raise AssertionError("timed out")


@pytest.mark.parametrize("damage", ["not a database", "missing", "torn page"])
def test_the_index_is_rebuilt_from_the_markdown_files(saved: Sandbox, damage: str) -> None:
    index = saved.index()
    if damage == "missing":
        shutil.rmtree(index.parent)
    elif damage == "torn page":
        raw = bytearray(index.read_bytes())
        raw[200:] = b"\xff" * (len(raw) - 200)
        index.write_bytes(raw)
    else:
        index.write_bytes(b"this is not a database at all" * 50)
    sessions = iter(range(1000))
    assert _wait_for(lambda: _BODY in saved.ask(session=f"r{next(sessions)}"))


def test_a_locked_index_does_not_hold_the_prompt(saved: Sandbox) -> None:
    db = sqlite3.connect(saved.index(), isolation_level=None)
    db.execute("BEGIN EXCLUSIVE")
    try:
        (saved.files()[0].parent / "new.md").write_text("another note\n", encoding="utf-8")
        saved.ask()
        out = saved.hook("UserPromptSubmit", prompt="Never push to main directly.")
        # The file is the memory. The index catches up later.
        assert "saved your instruction" in out["systemMessage"]
    finally:
        db.execute("ROLLBACK")
        db.close()
    assert len(saved.files()) == 3
    store = qm.open_store(saved.files()[0].parent, saved.index())
    assert store._connect().execute("PRAGMA busy_timeout").fetchone()[0] <= 50  # milliseconds
    store.close()
    # The next event after the lock is gone brings the index back in step.
    saved.ask()
    db = sqlite3.connect(saved.index())
    assert db.execute("SELECT count(*) FROM memory").fetchone() == (3,)
    db.close()


def _handle(box: Sandbox, monkeypatch: pytest.MonkeyPatch, **fields: object) -> tuple[str, str]:
    """One prompt event in this process: (what the hook prints, what it logs)."""
    monkeypatch.setenv("HOME", str(box.home))
    monkeypatch.setenv("USERPROFILE", str(box.home))
    log: list[str] = []
    payload = {"session_id": "s2", "cwd": str(box.repo), **fields}
    return qm.handle("UserPromptSubmit", payload, str(box.data), log.append)[0], "\n".join(log)


def test_recall_gives_up_at_its_deadline(saved: Sandbox, monkeypatch: pytest.MonkeyPatch) -> None:
    assert qm.RECALL_DEADLINE_S <= 0.2
    monkeypatch.setattr(qm, "RECALL_DEADLINE_S", -1.0)  # over before it starts
    assert _handle(saved, monkeypatch, prompt=_ASK) == (
        "",
        "quiet memory skipped UserPromptSubmit: TimeoutError",
    )
    # A save does not depend on the lookup.
    out, _ = _handle(saved, monkeypatch, prompt="Never push to main directly.")
    assert "saved your instruction" in out
    monkeypatch.setattr(qm, "RECALL_DEADLINE_S", 600.0)
    assert _BODY in _handle(saved, monkeypatch, prompt=_ASK)[0]


def test_a_deadline_after_the_lookup_keeps_what_the_prompt_points_at(
    saved: Sandbox, monkeypatch: pytest.MonkeyPatch
) -> None:
    answers = iter([False, True])  # in time for the lookup, late for reading the notes
    monkeypatch.setattr(qm._Index, "late", lambda self: next(answers))
    assert _handle(saved, monkeypatch, prompt=_ASK) == ("", "")
    out = _edit(saved, "src/http_header.py", "x = 1\n", "x = 2\n")
    assert _BODY in out["hookSpecificOutput"]["additionalContext"]


def test_a_save_is_announced_even_when_the_lookup_fails(saved: Sandbox) -> None:
    index = saved.index()
    shutil.rmtree(index.parent)
    index.mkdir(parents=True)  # SQLite cannot open a folder
    out = saved.hook("UserPromptSubmit", prompt="Never push to main directly.")
    assert "saved your instruction" in out["systemMessage"]
    assert "quiet memory skipped UserPromptSubmit: OperationalError" in saved.log()


@pytest.mark.parametrize("event", ["UserPromptSubmit", "PostToolUse", "Stop", "SessionStart"])
def test_a_missing_home_never_breaks_a_hook(box: Sandbox, event: str) -> None:
    box.env["HOME"] = box.env["USERPROFILE"] = str(box.home / "gone")
    out = box.hook(
        event,
        prompt="Never push to main directly.",
        last_assistant_message="The root cause was `take_lock`.",
        tool_name="Edit",
        tool_input={"file_path": str(box.repo / "a.py"), "old_string": "a", "new_string": "b"},
    )
    assert "systemMessage" not in out
    assert not (box.home / "gone").exists()


@pytest.mark.parametrize(
    "fields",
    [{}, {"prompt": 5}, {"tool_name": "Bash"}, {"tool_name": "Edit", "tool_input": []}, {"cwd": 3}],
)
def test_odd_payloads_are_ignored(box: Sandbox, fields: dict) -> None:
    for event in ("UserPromptSubmit", "PostToolUse", "Stop"):
        assert box.hook(event, **fields) == {}


# -- list, undo, restore ---------------------------------------------------------------------


def test_list_says_where_a_memory_came_from_and_why_it_was_shown(saved: Sandbox) -> None:
    assert "never shown" in saved.run("list")
    saved.ask()
    listed = saved.run("list")
    assert f"{_SUBJECT}. {_BODY}" in listed
    assert f"source: commit {saved.sha[:9]}" in listed  # type: ignore[attr-defined]
    assert re.search(
        r"shown once, last \d{4}-\S+Z because the prompt mentions http_header\.py", listed
    )
    assert str(saved.files()[0]) in listed


def test_undo_stops_a_memory_and_restore_brings_it_back(saved: Sandbox) -> None:
    saved.hook("UserPromptSubmit", prompt="Never push to main directly.")
    assert len(saved.files()) == 2
    assert "Undone: 1 memory" in saved.run("undo")
    (left,) = saved.files()
    assert left.name.startswith("commit-")
    assert "Undone: 1 memory" in saved.run("undo", "last")
    assert saved.files() == []
    assert saved.ask() == ""
    # Saying it again does not bring back what was undone.
    saved.hook("UserPromptSubmit", prompt="Never push to main directly.")
    assert saved.files() == []
    assert "Restored: 1 memory" in saved.run("restore")
    assert _BODY in saved.ask(session="s3")
    assert "Restored: 1 memory" in saved.run("restore")
    assert len(saved.files()) == 2
    assert "Nothing to restore" in saved.run("restore")
    # The trash is outside the folders `mm` indexes.
    assert not list((saved.home / ".memtomem/memories").rglob("*undo*"))


def test_undo_a_session_a_note_or_everything(saved: Sandbox, tmp_path: Path) -> None:
    saved.hook("UserPromptSubmit", "s5", prompt="Never push to main directly.")
    saved.hook("UserPromptSubmit", "s5", prompt="Always run the linter before a commit.")
    assert "Undone: 2 memories" in saved.run("undo", "session", session="s5")
    (left,) = saved.files()
    assert "Nothing to undo" in saved.run("undo", "note-unknown")
    assert len(saved.files()) == 1
    assert "Undone: 1 memory" in saved.run("undo", left.stem)
    saved.run("restore")
    other = tmp_path / "other"
    other.mkdir()
    saved.git("init", "-q", cwd=other)
    saved.hook("UserPromptSubmit", prompt="Never rebase the release branch.", cwd=str(other))
    assert len(saved.files()) == 2
    assert "Undone: 2 memories" in saved.run("undo", "all")
    assert saved.files() == []


def test_the_commands_run_the_bundled_script_and_only_the_user_starts_them() -> None:
    readme = (_PLUGIN / "README.md").read_text(encoding="utf-8")
    names = {path.parent.name for path in _PLUGIN.glob("skills/*/SKILL.md")}
    assert names == {"memories", "undo", "restore"}
    for name in names:
        text = (_PLUGIN / "skills" / name / "SKILL.md").read_text(encoding="utf-8")
        # Listed for the user only, so the plugin adds nothing to the model's context while off.
        assert "\ndisable-model-invocation: true\n" in text
        action = "list" if name == "memories" else name
        command = re.search(r"```!\n(.+)\n```", text)
        assert command and re.search(rf'quiet_memory\.py" .*\b{action}\b', command.group(1))
        assert f"/memtomem-automation:{name}" in readme
    assert qm.UNDO_COMMAND == "/memtomem-automation:undo"
