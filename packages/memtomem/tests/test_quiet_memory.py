"""Quiet memory, the opt-in part of the Claude Code automation plugin.

Hooks run as child processes with a scratch home and plugin data directory. ``compat.json`` is
seeded with "no mm", so the developer's own ``mm`` and store are never touched.
"""

from __future__ import annotations

import contextlib
import importlib.util
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import threading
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
_ASK_SHORT = "frob_table and parse_header in http_header.py"
_ASK_MANY = "header_table and parse_header and raw_bytes in src/http_header.py"


def _load(path: Path = _MODULE) -> ModuleType:
    spec = importlib.util.spec_from_file_location(f"{path.stem}_under_test", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


qm = _load()


# The real dispatcher, with time limits that a slow machine cannot reach. Each limit has its own
# test, in this process.
_LAUNCH = f"""
import runpy, sys
sys.path.insert(0, {str(_PLUGIN / "bin")!r})
import quiet_memory
quiet_memory.RECALL_DEADLINE_S = 600.0
quiet_memory.GIT_DEADLINE_S = quiet_memory.DIFF_DEADLINE_S = 60.0
quiet_memory.PUBLISH_WAIT_S = quiet_memory.COMMIT_LOCK_WAIT_S = 60.0
sys.argv = [{str(_DISPATCHER)!r}, sys.argv[1]]
runpy.run_path(sys.argv[0], run_name="__main__")
"""


class Sandbox:
    def __init__(self, root: Path) -> None:
        self.home, self.data, self.repo = root / "home", root / "data", root / "repo"
        for path in (self.home, self.data, self.repo):
            path.mkdir()
        (root / "gitconfig").write_text(
            "[user]\n  name = T\n  email = t@example.invalid\n", encoding="utf-8"
        )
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
            GIT_CONFIG_GLOBAL=str(root / "gitconfig"),
            GIT_CONFIG_NOSYSTEM="1",
        )
        self.git("init", "-q")

    def git(self, *args: str, cwd: Path | None = None) -> str:
        return subprocess.run(
            ["git", *args],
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
        fields = {"duration_ms": 9000, "tool_name": "Bash", **fields}
        return self.hook("PostToolUse", session, tool_input={"command": command}, **fields)

    def note(self, name: str, session: str = "s1", cwd: Path | None = None) -> dict:
        """Commit a fix about *name*, as a session does, which saves it."""
        self.commit(f"{name}.py", f"{name} = True\n", f"fix: the cause was {name}", cwd=cwd)
        return self.committed(session, cwd=str(cwd or self.repo))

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
        return sorted((self.home / ".memtomem/quiet-memory").glob("*/*.md"))

    def index(self) -> Path:
        (path,) = (self.data / "quiet/index").glob("*.sqlite")
        return path

    def log(self) -> str:
        path = self.data / "hook.log"
        return path.read_text(encoding="utf-8") if path.exists() else ""


def _reply(stdout: str) -> dict:
    return {"stdout": stdout, "stderr": "", "interrupted": False}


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
    box.hook("UserPromptSubmit", prompt="How do I decode raw bytes in this project?")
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


def _nowhere(box: Sandbox, *words: str) -> None:
    """None of *words* is in any file quiet memory wrote: notes, index, session records, log."""
    for root in (box.data, box.home / ".memtomem"):
        for path in [p for p in root.rglob("*") if p.is_file()]:
            raw = path.read_bytes().lower()
            for word in words:
                assert word.lower().encode() not in raw, (word, path)


@pytest.mark.parametrize("where", ["body", "file name"])
def test_a_secret_in_the_message_or_a_file_name_keeps_the_commit_out(
    box: Sandbox, where: str
) -> None:
    token = _fake_token()
    body = f"{_BODY} The test used {token}." if where == "body" else _BODY
    path = "src/http_header.py" if where == "body" else f"src/{token}.py"
    sha = box.commit(path, _CODE, _SUBJECT, body)
    assert box.committed(tool_response=_reply(f"[main {sha[:7]}] x")) == {}
    assert box.files() == []
    assert "save skipped" in box.log()
    _nowhere(box, token)


@pytest.mark.parametrize("where", ["added line", "removed line", "emphasis"])
def test_a_secret_in_a_changed_line_leaves_out_every_name_and_hash(
    box: Sandbox, where: str
) -> None:
    token = _fake_token()
    leak = f"**password**: {token}\n" if where == "emphasis" else f'KEY = "{token}"\n'
    tainted = f"sesame_door = open_vault(first_key, second_key)\n{leak}"
    if where == "removed line":
        box.commit("conf/vault.py", tainted, "start the project")
        tainted = "sesame_door = open_vault(first_key, second_key)\n"
    for path, text in (
        ("conf/vault.py", tainted + "# rusty_gate\n"),
        ("src/http_header.py", _CODE),
    ):
        (box.repo / path).parent.mkdir(exist_ok=True)
        (box.repo / path).write_text(text, encoding="utf-8")
    sha = box.commit("other.py", "x = 1\n", _SUBJECT, _BODY)
    assert (
        "saved a fix" in box.committed(tool_response=_reply(f"[main {sha[:7]}] x"))["systemMessage"]
    )
    (path,) = box.files()
    meta, text = qm.parse_memory(path.read_text(encoding="utf-8"))
    # The message and the file names stay. The clean file gives nothing either: which file a match
    # belongs to cannot always be told.
    assert text == f"{_SUBJECT}. {_BODY}"
    assert meta["files"] == ["conf/vault.py", "other.py", "src/http_header.py"]
    assert "names" not in meta and "lines" not in meta
    assert "changed lines were left out" in box.log()
    _nowhere(box, token, "sesame", "rusty_gate", "first_key")


def _capture(root: Path, *files: dict, subject: str = _SUBJECT, body: str = _BODY) -> list[dict]:
    """The front matter of what one commit saves: one note or none."""
    store = qm.open_store(root / "store")
    commit = {"sha": "ab12", "time": _day(1), "subject": subject, "body": body, "files": files}
    saved = qm.capture_commit(store, commit)
    store.close()
    return [qm.parse_memory(Path(note.path).read_text(encoding="utf-8"))[0] for note in saved]


@pytest.mark.parametrize(
    "changes",
    [
        # Two matches, the second one across two files.
        [["password = sample", "client_secret ="], ["meadow_river42", "use_door(meadow_river42)"]],
        # The value only reads as one word without the emphasis marks.
        [["password = meadow_**river**"], ["read_table(meadow_river)"]],
        # The same value bare in another file.
        [["password = meadow_river"], ["use_door(meadow_river)", *_CODE.splitlines()]],
        # Only the two files together look like a secret.
        [["open_vault(first_key)", "-----BEGIN"], ["PRIVATE KEY-----", "close_vault(last_key)"]],
    ],
)
def test_one_match_anywhere_leaves_out_the_names_and_hashes_of_all_files(
    tmp_path: Path, changes: list[list[str]]
) -> None:
    files = [{"path": f"{n}.py", "added": lines, "removed": []} for n, lines in enumerate(changes)]
    (meta,) = _capture(tmp_path, *files)
    assert "names" not in meta and "lines" not in meta
    assert meta["files"] == ["0.py", "1.py"]


@pytest.mark.parametrize(
    ("line", "subject", "body", "path"),
    [
        ("password = meadow_river", "fix: rotate meadow_river for local tests", "", "a.py"),
        ("password = meadow_river", _SUBJECT, "It was **Meadow_River** before.", "a.py"),
        ("password = meadow_river", _SUBJECT, _BODY, "conf/old_meadow_river.py"),
        ("password = meadow_**river**", "fix: rotate meadow_river for local tests", "", "a.py"),
        ("password = hunter2", "fix: do not accept hunter2 any more", "", "a.py"),
        ("password =\n    meadow_river", "fix: rotate meadow_river for local tests", "", "a.py"),
        ("password: meadow-river-bank", "fix: rotate meadow-river-bank at night", "", "a.py"),
    ],
)
def test_a_value_beside_a_secret_label_that_the_message_or_a_path_repeats_refuses_the_commit(
    tmp_path: Path, line: str, subject: str, body: str, path: str
) -> None:
    clean = {"path": "b.py", "added": _CODE.splitlines(), "removed": []}
    files = [{"path": path, "added": line.split("\n"), "removed": []}, clean]
    assert _capture(tmp_path, *files, subject=subject, body=body) == []
    # The label alone, or a word of an untouched line, does not refuse it.
    files[0] = {"path": "a.py", "added": ["password = x", "", "", "meadow_river()"]}
    subject = "fix: ask for the password in meadow_river again"
    assert len(_capture(tmp_path, *files, subject=subject)) == 1


def test_a_label_at_the_end_of_what_is_read_refuses_the_commit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Its value may be on the next line, which was not read.
    monkeypatch.setattr(qm, "MAX_CODE_CHARS", 20)
    assert _capture(tmp_path, {"path": "a.py", "added": ["password =", "meadow_river"]}) == []


def _git_that_prints(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, text: str) -> None:
    monkeypatch.setattr(
        qm, "_git", lambda directory, arguments, limit, until: (text[:limit], len(text) >= limit)
    )


_HEAD = "ab12\x001700000000\x00a@b\x00a@b\x00fix: a thing\x00"


def test_a_file_that_was_cut_while_reading_gives_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def part(path: str, line: str) -> str:
        return f"diff --git a/{path} b/{path}\n@@ -0,0 +1 @@\n+{line}\n"

    first, second = part("a.py", "whole_line()"), part("b.py", "meadow_river_password = 1")
    text = f"{_HEAD}body\x00{first}{second}"
    monkeypatch.setattr(qm, "MAX_CODE_CHARS", 1000)
    _git_that_prints(tmp_path, monkeypatch, text)
    commit = qm.read_commit(str(tmp_path), "ab12", 0.0)
    assert [item["path"] for item in commit["files"]] == ["a.py", "b.py"]
    # Cut inside the name, so what is left no longer looks like a label.
    monkeypatch.setattr(qm, "MAX_CODE_CHARS", 1)
    cut = len(text) - len("_password = 1\n")
    monkeypatch.setattr(qm, "_git", lambda *_: (text[:cut], True))
    commit = qm.read_commit(str(tmp_path), "ab12", 0.0)
    assert commit["files"] == [{"path": "a.py", "added": ["whole_line()"], "removed": []}]
    # Cut inside the message: nothing at all.
    monkeypatch.setattr(qm, "_git", lambda *_: (_HEAD + "bo", True))
    assert qm.read_commit(str(tmp_path), "ab12", 0.0) is None


def test_a_large_file_that_is_not_read_does_not_cut_the_next_one_open(box: Sandbox) -> None:
    (box.repo / "big.svg").write_text("<path/>\n" * 60_000, encoding="utf-8")
    box.commit("next.py", _CODE, _SUBJECT, _BODY)
    box.committed()
    (path,) = box.files()
    meta, _ = qm.parse_memory(path.read_text(encoding="utf-8"))
    assert "names" not in meta and "lines" not in meta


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


def test_a_plain_title_is_enough_from_four_words_on() -> None:
    assert qm.worth_saving("Make block equations breakable", "")
    assert not qm.worth_saving("Refactor line building", "")


@pytest.mark.parametrize(
    ("subject", "body", "kept"),
    [
        ("test(cli): cover the age helper boundaries", "", False),
        ("docs: describe the retry limits", "The page now lists every limit there is.", False),
        ("docs(api)!: drop the old limits", "They went, because nobody could set them.", True),
        ("docs: explain retries because clients time out", "", True),
        ("fix: test the retry limits before use", "", True),
    ],
)
def test_a_test_or_docs_commit_needs_a_reason(subject: str, body: str, kept: bool) -> None:
    assert qm.worth_saving(subject, body) is kept


@pytest.mark.parametrize(
    "command",
    ["git commit --dry-run -m x", "git commit -qm x || true", "git log --grep=commit"],
)
def test_a_command_that_made_no_commit_saves_nothing(box: Sandbox, command: str) -> None:
    box.env["GIT_COMMITTER_DATE"] = "2020-01-01T00:00:00Z"
    box.commit("src/http_header.py", _CODE, _SUBJECT, _BODY)
    # The newest commit is old, so this `git commit` failed or was a dry run.
    assert box.committed(command=command) == {}
    assert box.files() == []


@pytest.mark.skipif(os.name == "nt", reason="needs a POSIX shell")
@pytest.mark.parametrize("cwd", ["repo", "parent"])
@pytest.mark.parametrize(
    "command",
    [
        "git add . && git commit -q -F - <<'E' && git log --oneline -1\n{subject}\n\n{body}\nE",
        "git add . && git commit -q -F - <<'E'\n{subject}\n\n{body}\nE\ngit log --oneline -1",
        "git add .; git commit -q -m '{subject}' -m '{body}'; git status --short | head -3",
        "git add . && git commit -q -m '{subject}' -m '{body}' 2>&1 | tail -2 || echo failed",
        "git add . && git commit -qam '{subject}' -m '{body}' && git log --oneline -1 | cat",
        "git add . && git commit -q -m \"$(cat <<'E'\n{subject}\n\n{body}\nE\n)\"; echo done",
        "git add . && git commit -m '{subject}' -m '{body}' | grep -v 'nothing'",
        "git -C '{repo}' add . ; git -C '{repo}' commit -q -m '{subject}' -m '{body}'",
        "git add . && git -c core.abbrev=9 -C '{repo}' commit -q -m '{subject}' -m '{body}'",
    ],
)
def test_a_quiet_commit_inside_a_compound_command_is_saved(
    box: Sandbox, command: str, cwd: str
) -> None:
    (box.repo / "http_header.py").write_text(_CODE, encoding="utf-8")
    command = command.format(subject=_SUBJECT, body=_BODY, repo=box.repo)
    where = box.repo
    if cwd == "parent":
        where = box.repo.parent
        command = f"cd {where} && true\ncd ./{box.repo.name} && {command}"
    start = time.monotonic()
    done = subprocess.run(
        ["sh", "-c", command], cwd=where, env=box.env, check=True, capture_output=True, text=True
    )
    spent = (time.monotonic() - start) * 1000
    out = box.committed(
        command=command, cwd=str(where), duration_ms=spent, tool_response=_reply(done.stdout)
    )
    assert "saved a fix from the commit" in out["systemMessage"]
    (path,) = box.files()
    assert qm.parse_memory(path.read_text(encoding="utf-8"))[1] == f"{_SUBJECT}. {_BODY}"
    assert path.parent.name == qm.project_name(os.path.realpath(box.repo))


def test_only_commits_the_checkout_gained_as_commits_are_taken(box: Sandbox) -> None:
    def gained() -> list[str]:
        git_dir = str(box.repo / ".git")
        return [commit.title for commit in qm.made_commits(git_dir, 0)]

    box.commit("a.py", "a = 1\n", "fix: the first one")
    main = box.git("branch", "--show-current")
    box.git("checkout", "-q", "-b", "side")
    box.commit("b.py", "b = 1\n", "fix: one on the side")
    box.git("checkout", "-q", main)
    box.commit("c.py", "c = 1\n", "fix: another on main")
    expected = ["fix: the first one", "fix: one on the side", "fix: another on main"]
    assert gained() == expected
    box.git("cherry-pick", "side")
    box.git("reset", "-q", "--hard", "HEAD~1")
    box.git("merge", "-q", "--no-edit", "side")
    box.git("reset", "-q", "--hard", "HEAD~1")
    box.git("rebase", "-q", "side")
    box.git("pull", "-q", "--no-rebase", str(box.repo), "side")
    assert gained() == expected
    # An amended commit counts once, as it is in the end, with every commit it stands for.
    before = box.git("rev-parse", "HEAD")
    for title in ("fix: amended once", "fix: amended twice"):
        box.git("commit", "-q", "--amend", "-m", title)
    (*_, last) = qm.made_commits(str(box.repo / ".git"), 0)
    assert last.sha == box.git("rev-parse", "HEAD")
    assert last.replaced[0] == before and len(last.replaced) == 2


def _worktrees(box: Sandbox, *names: str) -> list[Path]:
    box.git("commit", "-q", "--allow-empty", "-m", "start here")
    paths = [box.repo.parent / name for name in names]
    for path in paths:
        box.git("worktree", "add", "-q", str(path))
    return paths


@pytest.mark.skipif(os.name == "nt", reason="needs a POSIX shell")
@pytest.mark.parametrize("cwd", ["main", "other worktree"])
@pytest.mark.parametrize(
    "command",
    [
        "W={path}; cd \"$W\" && git add . && git commit -q -m '{subject}' -m '{body}'",
        "W={path}\ncd \"$W\" && git add -A && git commit -q -F - <<'E' && git log --oneline -1\n"
        "{subject}\n\n{body}\nE",
        "W={path}; git -C $W add .; printf '{subject}\\n\\n{body}\\n' > $W.txt; "
        "git -C $W commit -q -F $W.txt; git -C $W log --oneline -1 | cut -c1-9",
    ],
)
def test_a_commit_in_a_worktree_named_by_a_variable_is_saved(
    box: Sandbox, command: str, cwd: str
) -> None:
    linked, other = _worktrees(box, "linked", "other")
    (linked / "http_header.py").write_text(_CODE, encoding="utf-8")
    command = command.format(path=linked, subject=_SUBJECT, body=_BODY)
    where = box.repo if cwd == "main" else other
    done = subprocess.run(
        ["sh", "-c", command], cwd=where, env=box.env, check=True, capture_output=True, text=True
    )
    out = box.committed(command=command, cwd=str(where), tool_response=_reply(done.stdout))
    assert out["systemMessage"].count(_SUBJECT) == 1
    (path,) = box.files()
    assert qm.parse_memory(path.read_text(encoding="utf-8"))[1] == f"{_SUBJECT}. {_BODY}"
    assert path.parent.name == qm.project_name(os.path.realpath(box.repo))


def test_checkouts_that_gained_nothing_are_not_read(box: Sandbox) -> None:
    linked, quiet = _worktrees(box, "linked", "quiet")
    box.commit("a.py", _CODE, _SUBJECT, _BODY, cwd=linked)
    box.commit("b.py", _CODE, "fix: release the lock file on exit", _BODY, cwd=quiet)
    os.utime(box.repo / ".git/worktrees/quiet/logs/HEAD", (1, 1))
    # A log this old cannot hold a commit of this call, so it is not opened at all.
    command = (
        f"cd $W && git commit -m '{_SUBJECT}' && git commit -m 'fix: release the lock file on exit'"
    )
    out = box.committed(command=command)
    assert _SUBJECT in out["systemMessage"]
    assert len(box.files()) == 1


@pytest.mark.parametrize(
    "command",
    [
        "git commit -qm 'fix: something else here'",
        f"git commit -qm '{_SUBJECT} and as cp1252'",
        f'git commit -qm "Reland {_SUBJECT}"',
        "git log --grep=commit",
        "git commit --dry-run",
    ],
)
def test_a_recent_commit_in_another_worktree_is_left_to_its_own_session(
    box: Sandbox, command: str
) -> None:
    (linked,) = _worktrees(box, "linked")
    box.commit("a.py", _CODE, _SUBJECT, _BODY, cwd=linked)
    assert box.committed(command=command, tool_response=_reply("[main 1234567] x")) == {}
    assert box.files() == []
    # The session that made it still finds it, by its folder or by its title.
    assert _SUBJECT in box.committed("s2", cwd=str(linked))["systemMessage"]


def test_a_command_for_another_repository_leaves_this_one_alone(
    box: Sandbox, tmp_path: Path
) -> None:
    other = tmp_path / "other"
    other.mkdir()
    box.git("init", "-q", cwd=other)
    box.commit("a.py", _CODE, _SUBJECT, _BODY)  # another terminal, a moment ago
    box.commit("a.py", _CODE, "fix: release the lock file on exit", _BODY, cwd=other)
    out = box.committed(command=f"git -C {other} commit -qm x")
    assert "release the lock" in out["systemMessage"] and _SUBJECT not in out["systemMessage"]
    assert len(box.files()) == 1


def test_a_checkout_that_disappears_skips_only_itself(
    box: Sandbox, monkeypatch: pytest.MonkeyPatch
) -> None:
    linked, gone = _worktrees(box, "linked", "gone")
    monkeypatch.setenv("HOME", str(box.home))
    monkeypatch.setenv("USERPROFILE", str(box.home))
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", box.env["GIT_CONFIG_GLOBAL"])
    first = "fix: release the lock file on exit"
    box.commit("b.py", _CODE, first, _BODY, cwd=gone)
    box.commit("a.py", _CODE, _SUBJECT, _BODY, cwd=linked)
    git = qm.own_email

    def racing(folder: str, until: float) -> str:
        if os.path.basename(folder) == "gone" and gone.exists():
            shutil.rmtree(gone)
        return git(folder, until)

    monkeypatch.setattr(qm, "own_email", racing)
    payload = {
        "session_id": "s1",
        "cwd": str(box.repo),
        "tool_name": "Bash",
        "tool_input": {"command": f"git commit -m '{first}'; git commit -m '{_SUBJECT}'"},
        "duration_ms": 9000,
    }
    out = qm.handle("PostToolUse", payload, str(box.data), lambda message: None)
    assert _SUBJECT in out and first not in out


@pytest.mark.skipif(os.name == "nt", reason="needs a pipe")
def test_a_log_that_is_not_a_file_does_not_block(box: Sandbox) -> None:
    (linked,) = _worktrees(box, "linked")
    log = box.repo / ".git/worktrees/linked/logs/HEAD"
    log.unlink()
    os.mkfifo(log)
    box.commit("a.py", _CODE, _SUBJECT, _BODY)
    start = time.monotonic()
    assert _SUBJECT in box.committed()["systemMessage"]
    assert time.monotonic() - start < 60


def test_a_long_log_is_read_from_its_end(box: Sandbox) -> None:
    log = box.repo / ".git/logs/HEAD"
    box.commit("z.py", "z = 1\n", "start here")
    log.write_text("x" * 99 + "\n" + log.read_text(encoding="utf-8") * 900, encoding="utf-8")
    box.commit("a.py", _CODE, _SUBJECT, _BODY)
    assert _SUBJECT in box.committed()["systemMessage"]


@pytest.mark.skipif(os.name == "nt" or os.geteuid() == 0, reason="needs file permissions")
@pytest.mark.parametrize("part", ["trash", "batch"])
def test_nothing_is_saved_while_the_trash_cannot_be_read(saved: Sandbox, part: str) -> None:
    saved.run("undo")
    trash = saved.home / ".memtomem/quiet-memory-trash"
    folder = trash if part == "trash" else next(trash.iterdir())
    folder.chmod(0)
    try:
        assert saved.committed() == {}
        assert saved.files() == []
    finally:
        folder.chmod(0o700)


def test_an_original_published_late_goes_when_its_amended_note_is_seen_again(
    saved: Sandbox,
) -> None:
    (original,) = saved.files()
    late = original.read_bytes()
    saved.git("commit", "-q", "--amend", "-m", "fix: decode headers as cp1252 instead of latin-1")
    saved.committed()
    original.write_bytes(late)  # by a slower hook that had read the commit before
    assert saved.committed() == {}
    (left,) = saved.files()
    assert "cp1252" in left.read_text(encoding="utf-8")


@pytest.mark.parametrize("role", ["COMMITTER", "AUTHOR"])
def test_someone_elses_commit_in_another_worktree_is_not_saved(box: Sandbox, role: str) -> None:
    (linked,) = _worktrees(box, "linked")
    box.env[f"GIT_{role}_EMAIL"] = "bot@example.invalid"
    box.commit("a.py", _CODE, _SUBJECT, _BODY, cwd=linked)
    del box.env[f"GIT_{role}_EMAIL"]
    assert box.committed(command=f"cd $W && git commit -m '{_SUBJECT}'") == {}
    assert box.files() == []


def test_one_command_saves_at_most_the_newest_few(box: Sandbox) -> None:
    for number in range(qm.MAX_COMMITS + 3):
        box.commit("b.py", f"b = {number}\n", f"fix: change number {number}")
    box.committed(duration_ms=60_000)
    texts = "".join(path.read_text(encoding="utf-8") for path in box.files())
    assert len(box.files()) == qm.MAX_COMMITS
    assert f"number {qm.MAX_COMMITS + 2}\n" in texts and "number 2\n" not in texts


def test_a_commit_that_has_its_note_is_not_read_again(
    saved: Sandbox, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("HOME", str(saved.home))
    monkeypatch.setenv("USERPROFILE", str(saved.home))
    monkeypatch.setattr(qm, "_git", lambda *_: pytest.fail("git was started"))
    call = {"tool_name": "Bash", "tool_input": {"command": "git commit -q"}, "duration_ms": 9000}
    log: list[str] = []
    payload = {"session_id": "s1", "cwd": str(saved.repo), **call}
    assert qm.handle("PostToolUse", payload, str(saved.data), log.append) == ""
    assert log == []


def test_commits_in_two_repositories_are_both_saved(box: Sandbox, tmp_path: Path) -> None:
    other = tmp_path / "other"
    other.mkdir()
    box.git("init", "-q", cwd=other)
    box.commit("a.py", _CODE, _SUBJECT, _BODY)
    box.commit("a.py", _CODE, "fix: release the lock file on exit", _BODY, cwd=other)
    out = box.committed(command=f"git -C {box.repo} commit -qm x && cd {other} && git commit -qm y")
    assert _SUBJECT in out["systemMessage"] and "release the lock" in out["systemMessage"]
    assert len({path.parent for path in box.files()}) == 2
    assert "Undone: 2 memories" in box.run("undo")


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
    printed = _reply(f"[main {saved.git('rev-parse', '--short', 'HEAD')}] x")
    saved.committed(command="git commit --amend -m x", tool_response=printed)
    (path,) = saved.files()
    assert "cp1252" in path.read_text(encoding="utf-8")


@pytest.mark.parametrize("failure", ["git", "lock"])
def test_an_amended_note_stays_until_its_replacement_is_saved(
    saved: Sandbox, monkeypatch: pytest.MonkeyPatch, failure: str
) -> None:
    (before,) = saved.files()
    saved.git("commit", "-q", "--amend", "-m", "fix: decode headers as cp1252 instead of latin-1")
    monkeypatch.setenv("HOME", str(saved.home))
    monkeypatch.setenv("USERPROFILE", str(saved.home))
    for name, value in saved.env.items():
        if name.startswith("GIT_"):
            monkeypatch.setenv(name, value)
    if failure == "git":
        monkeypatch.setattr(qm, "read_commit", lambda *_: None)
    else:
        monkeypatch.setattr(qm, "COMMIT_LOCK_WAIT_S", 0.0)
    log: list[str] = []
    payload = {
        "session_id": "s1",
        "cwd": str(saved.repo),
        "tool_name": "Bash",
        "tool_input": {"command": "git commit --amend -m x"},
        "tool_response": _reply(f"[main {saved.git('rev-parse', '--short', 'HEAD')}] x"),
        "duration_ms": 9000,
    }
    with qm.locked(str(before.parent), 0) if failure == "lock" else contextlib.nullcontext():
        assert qm.handle("PostToolUse", payload, str(saved.data), log.append) == ""
    assert saved.files() == [before]
    (line,) = log
    assert line.startswith("a commit was not saved: ") and "cp1252" not in line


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


def test_a_response_without_the_mark_never_becomes_a_note(box: Sandbox) -> None:
    for text in (
        "The root cause was a stale lock in `take_lock`.",
        "We decided to keep `retry_limit` at 3 so that shutdown stays short.",
        "원인은 `take_lock`이 잠금을 풀지 않은 것이었습니다.",
    ):
        assert box.hook("Stop", last_assistant_message=text) == {}
    assert box.files() == []
    assert not (box.data / "quiet").exists()


_SETTLED = "`take_lock` in lock.py never waits, because a waiting hook would freeze the prompt."


def _marked(text: str) -> str:
    return f"Done, the tests pass.\n\nSaved for later: {text}"


def test_a_line_claude_marks_becomes_a_note(box: Sandbox) -> None:
    out = box.hook("Stop", last_assistant_message=_marked(_SETTLED))
    assert "saved a decision from the conversation" in out["systemMessage"]
    assert "hookSpecificOutput" not in out  # which would keep Claude going
    [note] = box.files()
    assert _SETTLED in note.read_text(encoding="utf-8")
    assert "source: a conversation" in box.run("list")
    # A later session gets it, the one that settled it does not, and the same line saves nothing.
    ask = "Should take_lock in lock.py wait a little when the lock is taken?"
    assert _SETTLED in box.ask(ask, "s2") and _SETTLED not in box.ask(ask, "s1")
    assert box.hook("Stop", last_assistant_message=_marked(_SETTLED)) == {}
    assert "Undone: 1 memory" in box.run("undo", "all")
    assert box.hook("Stop", last_assistant_message=_marked(_SETTLED)) == {}
    assert box.files() == []


@pytest.mark.parametrize(
    "text",
    [
        f"I would write:\n```\nSaved for later: {_SETTLED}\n```\nand nothing else.",
        f"The line starts with `Saved for later:` and then says {_SETTLED}",
        "Saved for later: nothing",
        "Saved for later:",
    ],
    ids=["quoted", "mentioned", "too-short", "empty"],
)
def test_only_a_marked_line_of_its_own_is_saved(box: Sandbox, text: str) -> None:
    assert box.hook("Stop", last_assistant_message=text) == {}
    assert box.files() == []


def test_a_settled_line_with_a_secret_is_refused_aloud(box: Sandbox) -> None:
    token = "ghp_" + "a1B2" * 9
    out = box.hook("Stop", last_assistant_message=_marked(f"deploys sign in with {token} for now."))
    assert "did not save" in out["systemMessage"] and token not in json.dumps(out)
    assert box.files() == [] and token not in box.log()


def test_the_start_of_a_session_asks_for_the_line_and_names_a_missing_mm(box: Sandbox) -> None:
    # This event looks for ``mm`` again, and CI has one.
    empty = box.home / "empty"
    empty.mkdir()
    box.env["PATH"] = str(empty)
    out = box.hook("SessionStart")["hookSpecificOutput"]["additionalContext"]
    assert out.startswith(qm.ASK_FOR_SETTLED) and "uv tool install" in out
    assert len(qm.ASK_FOR_SETTLED) <= qm.MAX_CONTEXT_CHARS
    # The dispatcher looks for the mark before it loads the module.
    assert f'"{qm.SETTLED_MARK}"' in _DISPATCHER.read_text(encoding="utf-8")


def test_a_prompt_never_becomes_a_note(box: Sandbox) -> None:
    for prompt in ("Never push to main directly.", "The root cause was `take_lock`, so fix it."):
        assert box.hook("UserPromptSubmit", prompt=prompt) == {}
    assert box.files() == []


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


def _edit(
    box: Sandbox, path: str, old: str, new: str, session: str = "s2", **fields: object
) -> dict:
    return box.hook(
        "PostToolUse",
        session,
        tool_name="Edit",
        tool_input={"file_path": str(box.repo / path), "old_string": old, "new_string": new},
        **fields,
    )


def test_editing_the_saved_lines_shows_the_memory(saved: Sandbox) -> None:
    out = _edit(saved, "src/http_header.py", _CODE, _CODE.replace("latin-1", "utf-8"))
    assert _BODY in out["hookSpecificOutput"]["additionalContext"]
    assert out["hookSpecificOutput"]["hookEventName"] == "PostToolUse"
    assert "the edit changes 2 lines it added" in out["systemMessage"]


_CHANGED = _CODE.replace("latin-1", "utf-8")


def _shell(box: Sandbox, command: str, printed: str, session: str = "s2", **fields: object) -> str:
    """What a note says that appears after a shell command, or nothing."""
    out = box.committed(session, command, tool_response=_reply(printed), **fields)
    return out.get("hookSpecificOutput", {}).get("additionalContext", "")


def _change(box: Sandbox, *options: str, where: Path | None = None) -> str:
    """Change the noted file as a shell command would, and print the diff."""
    ((where or box.repo) / "src/http_header.py").write_text(_CHANGED, encoding="utf-8")
    return box.git(*options, "diff", cwd=where)


@pytest.mark.parametrize(
    "command",
    [
        "git diff",
        "cd src && git diff -- . | head -150",
        "sed -i s/latin-1/utf-8/ src/http_header.py\ngit --no-pager -c color.ui=never diff HEAD",
        "R=$HOME/x; R2=src; git status; git -C ./$R2 diff main...HEAD",
        "(git diff)",
    ],
)
def test_a_diff_that_claude_printed_shows_the_note_about_it(saved: Sandbox, command: str) -> None:
    printed = f"On branch main\n{_change(saved)}\n-rw-r--r-- 1 t t 0 x\n"
    assert _BODY in _shell(saved, command, printed)
    assert _shell(saved, command, printed) == ""  # once in a session
    # The session that made the commit knows it.
    assert _shell(saved, command, printed, session="s1") == ""


def test_the_reason_speaks_of_the_diff(saved: Sandbox) -> None:
    out = saved.committed("s2", "git diff", tool_response=_reply(_change(saved)))
    assert "because the diff changes 1 line it added" in out["systemMessage"]


@pytest.mark.parametrize(
    "command",
    ["git show", "git log -p -1", "git stash show -p"],
)
def test_a_diff_counts_whichever_git_command_printed_it(saved: Sandbox, command: str) -> None:
    assert _BODY in _shell(saved, command, _change(saved))


def test_a_diff_that_has_nothing_to_do_with_a_note_stays_silent(saved: Sandbox) -> None:
    assert _shell(saved, "git diff", "") == ""
    (saved.repo / "src/http_header.py").write_text(_CODE + "x = 1\n", encoding="utf-8")
    assert _shell(saved, "git diff --stat", saved.git("diff", "--stat")) == ""
    assert _shell(saved, "git diff", saved.git("diff")) == ""


def test_a_file_without_changed_lines_shows_nothing(saved: Sandbox) -> None:
    note = saved.files()[0]
    session = qm.Session(str(saved.data), "s2", note.parent.name)
    session.point({note.stem: 1.0})  # with the file name alone this would be enough
    names = "a/src/http_header.py b/src/http_header.py"
    mode = f"diff --git {names}\nold mode 100644\nnew mode 100755\n"
    assert _shell(saved, "git diff", mode) == ""
    lines = "--- a/src/http_header.py\n+++ b/src/http_header.py\n@@ -9 +9 @@\n-x = 1\n+x = 2\n"
    assert _BODY in _shell(saved, "git diff", mode + lines)


@pytest.mark.skipif(os.name == "nt", reason="needs a POSIX shell")
def test_reading_a_diff_starts_no_git(saved: Sandbox, monkeypatch: pytest.MonkeyPatch) -> None:
    """A repository's filters run in git, so the hook must leave them alone."""
    monkeypatch.setenv("HOME", str(saved.home))
    monkeypatch.setattr(qm, "RECALL_DEADLINE_S", 600.0)
    monkeypatch.setattr(qm, "_git", lambda *_: pytest.fail("git was started"))
    call = {"tool_name": "Bash", "tool_input": {"command": "git diff"}}
    payload = {"session_id": "s2", "cwd": str(saved.repo), **call}
    payload["tool_response"] = _reply(_change(saved))
    log: list[str] = []
    assert _BODY in qm.handle("PostToolUse", payload, str(saved.data), log.append)
    assert log == []


def test_the_edit_that_a_note_fits_best_is_chosen_and_the_most_changed_come_first(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    lines = [f"value_{n} = compute_total(first_{n}, second_{n})" for n in range(4)]
    marks = [qm._fingerprint(line) for line in lines]
    store = _notes(
        tmp_path,
        {"text": "About a", "created": _day(1), "lines": marks[:1], "files": ["a.py"]},
        {"text": "About b", "created": _day(1), "lines": marks[1:], "files": ["b.py"]},
    )
    a = {"path": "a.py", "old": lines[0], "new": ""}
    b = {"path": "b.py", "old": "\n".join(lines[1:]), "new": ""}
    other = {"path": "c.py", "old": "x = 1\n" * 200, "new": ""}
    assert qm.best_edit(store, [a, other, b], set(), {}) is b
    assert qm.best_edit(store, [a, other, b], {"commit-1"}, {}) is a
    assert qm.best_edit(store, [other], set(), {}) is None
    # Out of time after the first one, which is the one with the most replaced text.
    clock = iter([0.0, 0.0, 0.0, 9.0, 9.0, 9.0])
    monkeypatch.setattr(qm.time, "perf_counter", lambda: next(clock, 9.0))
    monkeypatch.setattr(qm._Index, "late", lambda self: False)
    assert qm.best_edit(store, [a, b], set(), {}) is b


def test_a_diff_shows_only_notes_of_the_sessions_own_project(
    saved: Sandbox, tmp_path: Path
) -> None:
    """Where a diff was made is not checked. The notes come from one project whatever it says."""
    other = tmp_path / "other"
    other.mkdir()
    saved.git("init", "-q", cwd=other)
    saved.commit("src/http_header.py", _CODE, "fix: the other project's own reason", cwd=other)
    assert "saved" in saved.committed(cwd=str(other))["systemMessage"]
    context = _shell(saved, f"git -C '{other}' diff", _change(saved, where=other))
    assert _BODY in context and "other project" not in context
    (linked,) = _worktrees(saved, "linked")
    assert _BODY in _shell(saved, "git diff", _change(saved), session="s3", cwd=str(linked))


def test_a_note_edited_by_hand_is_shown_at_the_next_diff(saved: Sandbox) -> None:
    printed = _change(saved)
    (path,) = saved.files()
    path.write_text(path.read_text(encoding="utf-8") + " More of it.\n", encoding="utf-8")
    first = _shell(saved, "git diff", printed)
    assert "More of it." in (first or _shell(saved, "git diff", printed))


def test_a_damaged_index_is_rebuilt_after_a_diff(
    saved: Sandbox, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("HOME", str(saved.home))
    monkeypatch.setenv("USERPROFILE", str(saved.home))
    call = {"tool_name": "Bash", "tool_input": {"command": "git diff"}}
    payload = {"session_id": "s2", "cwd": str(saved.repo), **call}
    payload["tool_response"] = _reply(_change(saved))
    log: list[str] = []

    def damaged(*_: object, **__: object) -> None:
        raise sqlite3.DatabaseError("malformed")

    started: list[object] = []
    monkeypatch.setattr(qm, "best_edit", damaged)
    monkeypatch.setattr(qm, "start_sync", started.append)
    assert qm.handle("PostToolUse", payload, str(saved.data), log.append) == ""
    assert log == ["index was damaged; rebuilding it from the Markdown files"]
    assert len(started) == 1


def _parsed(text: str, cut: bool = False) -> list[tuple]:
    return [(f["path"], f["removed"], f["added"]) for f in qm._diff_files(text, cut)]


def test_only_the_lines_a_hunk_counts_are_changes() -> None:
    diff = (
        "diff --git a/a.py b/a.py\n--- a/a.py\n+++ b/a.py\n@@ -1,2 +1,2 @@ def f\n x\n--- y\n+z\n"
    )
    one = ("a.py", ["-- y"], ["z"])
    assert _parsed(diff) == [one]
    assert _parsed(f"-rw-r--r-- 1 x\n{diff}- a list\n+ another\n--- a/b.py\n") == [one]
    assert _parsed(diff.replace("\n", "\r\n")) == [("a.py", ["-- y\r"], ["z\r"])]
    assert _parsed(diff + diff.replace("a.py", "b.py"), cut=True) == [one]
    # Output with a gap: the next file is not swallowed.
    gap = diff.replace("+z\n", "[9 lines truncated]\n")
    assert _parsed(gap + diff) == [("a.py", ["-- y"], []), one]
    # One side is complete: a line more of it is not part of the hunk, nor is what follows.
    more = "diff --git a/a.py b/a.py\n--- a/a.py\n+++ b/a.py\n@@ -1 +1 @@\n-x\n-err\n+z\n"
    assert _parsed(more) == [("a.py", ["x"], [])]
    more = more.replace("-err\n+z", "+z\n+err").replace("-1 +1", "-1,2 +1")
    assert _parsed(more) == [("a.py", ["x"], ["z"])]
    hunk = "@@ -8 +8 @@\n-no\n+no2\n"
    assert _parsed(f"{diff}other\n{hunk}") == [one]
    assert _parsed(f"{diff}\\ No newline at end of file\n{hunk}") == [
        ("a.py", ["-- y", "no"], ["z", "no2"])
    ]
    mode = "diff --git a/run.sh b/run.sh\nold mode 100644\nnew mode 100755\n"
    assert _parsed(f"{mode}done\n{hunk}") == [("run.sh", [], [])]


@pytest.mark.parametrize(
    ("names", "path"),
    [
        ("--- a/old.py\n+++ b/new.py", "new.py"),
        ("--- i/src/a.py\n+++ w/src/a.py", "src/a.py"),
        ("--- src/a.py\n+++ src/a.py", "src/a.py"),
        ("--- a/a.py\n+++ a/a.py", "a/a.py"),
        ("--- a/a b.py\t\n+++ b/a b.py\t", "a b.py"),
    ],
)
def test_the_path_of_a_diff_is_read_in_each_way_git_writes_it(names: str, path: str) -> None:
    text = f"diff --git a/old.py b/new.py\nsimilarity index 90%\n{names}\n@@ -1 +1 @@\n-x\n+y\n"
    assert _parsed(text) == [(path, ["x"], ["y"])]


def test_a_header_alone_gives_a_path_only_when_both_names_agree() -> None:
    def path(names: str, more: str = "") -> str:
        ((path, _, _),) = _parsed(f"diff --git {names}\n{more}")
        return path

    assert path("a/src/x.py b/src/x.py") == "src/x.py"
    assert path("a/x.py a/x.py") == "a/x.py"  # --no-prefix
    assert path("a/gone.py b/gone.py", "--- a/gone.py\n+++ /dev/null\n") == "gone.py"
    assert path("a/new.py a/new.py", "--- /dev/null\n+++ a/new.py\n") == "a/new.py"
    assert path("a/x b/longname.py") == ""
    assert path("a/x b/longname.py", "rename from x\nrename to longname.py\n") == "longname.py"
    names = "rename from a/old.py\nrename to b/new.py\n--- a/old.py\n+++ b/new.py\n"
    assert path("a/old.py b/new.py", names) == "b/new.py"  # --no-prefix
    # `git diff HEAD:x.py HEAD:other.py` names two files and has no line about a rename.
    two = "diff --git a/x.py b/other.py\n--- a/x.py\n+++ b/other.py\n"
    assert _parsed(f"diff --git a/old.py b/new.py\n{names}{two}")[1][0] == "other.py"
    assert path("a/x b/longname.py", 'copy to "long\\tname.py"\n') == "long name.py"


@pytest.mark.skipif(os.name == "nt", reason="Windows does not allow these names")
@pytest.mark.parametrize("quote", ["true", "false"])
def test_a_quoted_path_is_the_real_one(box: Sandbox, quote: str) -> None:
    names = sorted(['a"b.py', "back\\slash.py", "한글 이름.py", "plain.py"])
    for name in names:
        (box.repo / name).write_text("x = 1\n", encoding="utf-8")
    box.git("add", ".")
    box.git("commit", "-q", "-m", "start")
    (box.repo / names[0]).chmod(0o755)  # a file without a hunk has only the first line
    for name in names[1:]:
        (box.repo / name).write_text("x = 2\n", encoding="utf-8")
    printed = box.git("-c", f"core.quotePath={quote}", "diff")
    assert sorted(path for path, _, _ in _parsed(printed)) == names


@pytest.mark.parametrize("tool", ["Bash", "Edit"])
def test_a_reason_quotes_nothing_from_code(box: Sandbox, tool: str) -> None:
    """Any name in code can be a secret, also when its label is on a line that did not change."""
    name, label = "Meadow_River42.py", "pass" + "word:"
    box.commit(name, "def meadow_river42(raw_bytes):\n    pass\n", _SUBJECT, "It had a reason.")
    box.committed()
    (note,) = box.files()
    session = qm.Session(str(box.data), "s2", note.parent.name)
    session.point({note.stem: 1.0})
    if tool == "Edit":
        out = _edit(box, name, "raw_bytes", "meadow_river42")
    else:
        head = f"diff --git a/{name} b/{name}\n"
        diff = f"{head}@@ -1,2 +1,2 @@\n {label}\n-    raw_bytes\n+    meadow_river42\n"
        out = box.committed("s2", "git diff", tool_response=_reply(diff))
    record = json.loads((Path(session.folder) / f"{note.stem}.json").read_text(encoding="utf-8"))
    what = "diff" if tool == "Bash" else "edit"
    assert record["why"] == (
        f"the {what} is in a file it changed, uses 2 of its names and it matches your last request"
    )
    assert record["why"] in out["systemMessage"]
    assert "river" not in out["systemMessage"].lower()


def test_a_file_name_over_two_lines_is_checked_as_one(tmp_path: Path) -> None:
    label = "REPORT_TOKEN\\n=" + "sample123.py"
    ((path, _, _),) = _parsed(f'diff --git "a/{label}" "b/{label}"\n')
    assert "\n" not in path and qm._unsafe(path)
    assert _capture(tmp_path, {"path": path, "added": ["x = 1"]}) == []


def test_the_same_file_alone_is_not_enough(saved: Sandbox) -> None:
    assert _edit(saved, "src/http_header.py", "x = 1\n", "x = 2\n") == {}


_WEAK_ASK = "Accented letters look odd when old servers send a reply"


def test_a_weak_request_and_the_same_file_together_are_enough(saved: Sandbox) -> None:
    assert saved.ask(_WEAK_ASK) == ""
    # "ok" points at nothing, so the request before it still counts.
    assert saved.ask("ok, go on") == ""
    out = _edit(saved, "src/http_header.py", "x = 1\n", "x = 2\n")
    assert _BODY in out["hookSpecificOutput"]["additionalContext"]
    assert (
        "the edit is in a file it changed and it matches your last request" in out["systemMessage"]
    )
    # Another file, or a session that never asked, stays silent.
    saved.ask(_WEAK_ASK, session="s3")
    assert _edit(saved, "src/other.py", "x = 1\n", "x = 2\n", session="s3") == {}
    assert _edit(saved, "src/http_header.py", "x = 1\n", "x = 2\n", session="s4") == {}


def test_the_session_keeps_ids_and_no_words_of_the_prompt(saved: Sandbox) -> None:
    saved.ask(_WEAK_ASK)
    (state,) = (saved.data / "quiet/sessions/s2").glob("*/last-prompt")
    assert json.loads(state.read_text(encoding="utf-8")) == {
        f"commit-{saved.sha[:16]}": 1.0  # type: ignore[attr-defined]
    }
    saved.ask(f"{_WEAK_ASK}\npassword = hunter2")
    assert not state.exists()
    assert _edit(saved, "src/http_header.py", "x = 1\n", "x = 2\n") == {}


def _holders(store: object, term: str) -> set[int]:
    """Every note the index holds *term* for, in either of its two places."""
    db = store._connect()  # type: ignore[attr-defined]
    held = {i for i, terms in db.execute("SELECT id, terms FROM held") if term in terms.split("\n")}
    for (ids,) in db.execute("SELECT ids FROM posts WHERE term = ?", (term,)):
        held.update(qm.array("I", ids))
    return held


def _notes(root: Path, *notes: dict):  # type: ignore[no-untyped-def]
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
    store = _notes(tmp_path, {"text": text, "created": _day(9)}, {"text": text, "created": _day(2)})
    found = qm.recall(store, prompt="frob_table and widget_map")
    assert [item.memory_id for item in found] == ["commit-0", "commit-1"]


def test_the_first_line_of_a_prompt_weighs_more_than_the_rest(tmp_path: Path) -> None:
    store = _notes(
        tmp_path,
        {"text": "Quokka zebra lantern biscuit", "created": _day(1)},
        {"text": "Walrus pelican trombone gazebo", "created": _day(2)},
    )
    ask = "quokka zebra lantern biscuit\n\nwalrus pelican trombone gazebo"
    found = qm.recall(store, prompt=ask)
    assert found[0].memory_id == "commit-0"


@pytest.mark.parametrize(
    ("first_line", "shown"),
    [
        ("어제 진행하던 일을 이어서 살펴보고 원인을 자세히 적은 다음 고쳐줘", ["commit-0"]),
        # Words in English that no note knows still count against a match.
        ("quokka zebra lantern biscuit walrus pelican trombone gazebo", []),
        ("어제 하던 일을 살펴봐줘 quokka zebra lantern biscuit walrus pelican trombone gazebo", []),
    ],
)
def test_korean_words_do_not_make_a_match_with_english_notes_harder(
    tmp_path: Path, first_line: str, shown: list[str]
) -> None:
    # The share of unknown words takes effect as the store grows, so there are many notes.
    others = [{"text": f"Keep the order of part{n}", "created": _day(1)} for n in range(300)]
    note = {"text": "Make frob_zebu skip empty rows.", "created": _day(9)}
    store = _notes(tmp_path, note, *others)
    found = qm.recall(store, prompt=f"{first_line}\nfrob_zebu")
    assert [item.memory_id for item in found] == shown


def test_korean_words_that_notes_know_make_a_match_easier(tmp_path: Path) -> None:
    others = [{"text": f"Keep the order of part{n}", "created": _day(1)} for n in range(297)]
    notes = [{"text": f"정산 환불 반올림 오차 part{n}", "created": _day(9)} for n in range(4)]
    store = _notes(tmp_path, *notes, *others)
    found = qm.recall(store, prompt="확인해줘\n정산 환불 반올림 오차")
    assert {item.memory_id for item in found} == {f"commit-{n}" for n in range(4)}


@pytest.mark.parametrize(
    ("word", "holders", "shown"),
    [
        ("정산", 1, []),
        ("정산", 300, []),  # in too many notes to score, and still known
        ("수정", 300, ["commit-0"]),  # an everyday word says nothing either way
    ],
)
def test_one_known_korean_word_is_enough_to_count_the_unknown_ones(
    tmp_path: Path, word: str, holders: int, shown: list[str]
) -> None:
    others = [
        {"text": f"Keep the order of part{n}" + f" {word}" * (n < holders), "created": _day(1)}
        for n in range(300)
    ]
    note = {"text": "Make frob_zebu skip empty rows.", "created": _day(9)}
    store = _notes(tmp_path, note, *others)
    ask = f"{word} 어제 진행하던 일을 이어서 살펴보고 원인을 자세히 적은 다음 고쳐줘\nfrob_zebu"
    assert [item.memory_id for item in qm.recall(store, prompt=ask)] == shown


def test_unknown_korean_words_count_once_a_note_knows_one_of_them(tmp_path: Path) -> None:
    # Else the newer notes, which share only everyday words with the request, take every place.
    bus = {"text": "공항버스 노선별 배차 운행 누락 수정", "created": _day(1)}
    others = [{"text": f"정렬 방식 개선 part{n}", "created": _day(2)} for n in range(294)]
    backup = "백업 시작 시간 종료 간격 검증"
    newer = [{"text": f"{backup} part{n}", "created": _day(9)} for n in range(6)]
    store = _notes(tmp_path, bus, *others, *newer)
    ask = (
        "어제 진행하던 일을 이어서 살펴보고 원인을 자세히 적은 다음 고쳐줘\n"
        "공항버스 노선별 배차 간격과 운행 시작 시간, 종료 시간"
    )
    assert [item.memory_id for item in qm.recall(store, prompt=ask)] == ["commit-0"]


def test_a_line_counts_for_the_last_change_that_added_it(tmp_path: Path) -> None:
    lines = [f"value_{n} = compute_total(first_{n}, second_{n})" for n in range(4)]
    marks = [qm._fingerprint(line) for line in lines]
    store = _notes(
        tmp_path,
        {"text": "The later note", "created": _day(9), "lines": marks, "files": ["a.py"]},
        {"text": "The earlier note", "created": _day(1), "lines": marks, "files": ["a.py"]},
    )
    found = qm.recall(store, edit={"path": "a.py", "old": "\n".join(lines), "new": ""})
    assert [item.text for item in found] == ["The later note"]


def test_each_later_change_to_the_file_makes_an_older_note_less_likely(tmp_path: Path) -> None:
    notes = [{"text": f"Note {n}", "created": _day(n + 1), "files": ["a.py"]} for n in range(12)]
    store = _notes(tmp_path, *notes)
    edit = {"path": "a.py", "old": "x = 1", "new": "x = 2"}
    for oldest_or_newest, shown in (("commit-0", []), ("commit-11", ["commit-11"])):
        found = qm.recall(store, edit=edit, pointed={oldest_or_newest: 0.45})
        assert [item.memory_id for item in found] == shown


def test_a_request_passed_as_text_counts_like_the_remembered_one(tmp_path: Path) -> None:
    store = _notes(tmp_path, {"text": "Quokka zebra lantern", "files": ["a.py"]})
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
    target = box.home / ".memtomem/quiet-memory" / name
    target.parent.mkdir(parents=True, exist_ok=True)
    shutil.move(box.home / "scratch", target)


def test_one_event_shows_at_most_six_within_the_limit(box: Sandbox) -> None:
    _many(box, 9, f"{_ASK_SHORT} <b>.")
    context = box.ask(_ASK_SHORT)
    assert context.count("\n- ") == 6 == qm.MAX_SURFACED
    assert len(context) <= qm.MAX_CONTEXT_CHARS == 500
    assert "<" not in context.replace(qm.FRAME, "")


def test_a_second_prompt_moves_on_to_what_was_not_shown(box: Sandbox) -> None:
    _many(box, 12, f"{_ASK_SHORT}.")
    first, second = box.ask(_ASK_SHORT), box.ask(_ASK_SHORT)
    assert first.count("\n- ") == second.count("\n- ") == 6
    assert len(list((box.data / "quiet/sessions/s2").glob("*/*.json"))) == 12


def test_long_memories_are_cut_to_the_limit(box: Sandbox) -> None:
    _many(box, 6)
    context = box.ask(_ASK_MANY)
    assert 300 < len(context) <= 500
    # Only what was really shown counts as shown.
    records = list((box.data / "quiet/sessions/s2").glob("*/*.json"))
    assert len(records) == context.count("\n- ")


def test_the_best_note_brings_its_reason_and_the_others_their_title(tmp_path: Path) -> None:
    reason = "It dropped rows, because the lock was gone. " + "More about this follows here. " * 9
    notes = [
        {"text": f"Fix frob_table in case {n}. {reason}"[:320], "created": _day(n + 1)}
        for n in range(4)
    ]
    store = _notes(tmp_path, *notes)
    found = qm.recall(store, prompt="frob_table")
    assert found[0].text.startswith("Fix frob_table in case 3. It dropped rows, because")
    assert len(found[0].text) <= qm.FIRST_TEXT_CHARS
    assert found[0].label == "commit " + f"{3:040x}"[:9] + ", 2026-01-04"
    assert [(item.text, item.label) for item in found[1:]] == [
        ("Fix frob_table in case 2.", "2026-01-03"),
        ("Fix frob_table in case 1.", "2026-01-02"),
        ("Fix frob_table in case 0.", "2026-01-01"),
    ]
    # Alone, a note has room for all it holds.
    (last,) = qm.recall(store, prompt="frob_table", seen={item.memory_id for item in found[:3]})
    assert last.text == notes[0]["text"].strip()


def test_a_title_ends_where_the_subject_does(tmp_path: Path) -> None:
    store = qm.open_store(tmp_path / "store")
    subjects = ("Fix frob_table, e.g. for joins", "Fix frob_table", "Fix frob_table, rows etc.")
    for number, subject in enumerate(subjects):
        body = "because old locks were stale, requests failed."
        commit = {"sha": f"ab{number}", "time": _day(9 - number), "subject": subject, "body": body}
        assert qm.capture_commit(store, commit)
    leading = {"sha": "ff", "time": _day(20), "subject": "Fix frob_table lock", "body": ""}
    assert qm.capture_commit(store, leading)
    found = qm.recall(store, prompt="frob_table lock")
    assert sorted(item.text for item in found[1:]) == [
        "Fix frob_table, e.g. for joins.",
        "Fix frob_table, rows etc.",
        "Fix frob_table.",
    ]


def test_titles_follow_an_edit_only_behind_a_note_that_is_sure(tmp_path: Path) -> None:
    notes = [{"text": f"Note {n}", "created": _day(n + 1), "files": ["a.py"]} for n in range(3)]
    store = _notes(tmp_path, *notes)
    edit = {"path": "a.py", "old": "x = 1", "new": "x = 2"}
    # 3.5 for the file less its other changes: a fifth of a request makes a title, not a first note.
    assert qm.recall(store, edit=edit, pointed={"commit-2": 0.2}) == []
    found = qm.recall(store, edit=edit, pointed={"commit-2": 0.9, "commit-1": 0.2})
    assert [item.memory_id for item in found] == ["commit-2", "commit-1"]


def test_a_question_in_words_no_note_knows_needs_more(tmp_path: Path) -> None:
    filler = [f"Note {n} about frob_table and gadget_list_{n} here" for n in range(600)]
    texts = ["Quokka zebra lantern biscuit", *filler]
    store = _notes(tmp_path, *({"text": text, "created": _day(1)} for text in texts))
    ask = "Trouble today\nquokka zebra lantern biscuit"
    assert [item.memory_id for item in qm.recall(store, prompt=ask)] == ["commit-0"]
    strange = " ".join(f"{a}{b}orix" for a in "bcdfgklmnp" for b in "aeiou")
    assert qm.recall(store, prompt=f"{ask} {strange}") == []


@pytest.mark.parametrize(("words", "shown"), [(3, 0), (4, 1)])
def test_words_alone_must_be_many(tmp_path: Path, words: int, shown: int) -> None:
    store = _notes(tmp_path, {"text": "Quokka zebra lantern biscuit"})
    ask = " ".join("quokka zebra lantern biscuit".split()[:words])
    assert len(qm.recall(store, prompt=ask)) == shown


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
        qm.handle("UserPromptSubmit", payload, str(saved.data), lambda message: None)
        for _ in range(2)
    ]
    assert _BODY in answers[0]
    assert answers[1] == ""


def test_when_the_leading_note_is_taken_its_titles_are_not_shown_alone(
    saved: Sandbox, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("HOME", str(saved.home))
    monkeypatch.setenv("USERPROFILE", str(saved.home))
    monkeypatch.setattr(qm, "RECALL_DEADLINE_S", 600.0)
    store = qm.open_store(saved.files()[0].parent, saved.index())
    for name in ("strong", "middle", "weak"):
        meta = {"files": ["a.py"], "created": _day(1), "source": name}
        store.save(name, meta, f"Note {name}. It has a reason.")
    store.close()
    path = str(saved.repo / "a.py")
    tool_input = {"file_path": path, "old_string": "x = 1", "new_string": "x = 2"}
    payload = {"cwd": str(saved.repo), "tool_name": "Edit", "tool_input": tool_input}

    def edit(session: str, weights: dict, taken: str) -> str:
        project = saved.files()[0].parent.name
        qm.Session(str(saved.data), session, project).point(weights)
        claim = qm.Session.claim
        # Another hook takes that note between this one's lookup and its claim.
        with monkeypatch.context() as patch:
            patch.setattr(
                qm.Session,
                "claim",
                lambda self, name, record: name != taken and claim(self, name, record),
            )
            out = qm.handle(
                "PostToolUse", {"session_id": session, **payload}, str(saved.data), lambda _: None
            )
        return json.loads(out)["hookSpecificOutput"]["additionalContext"] if out else ""

    weak = {"strong": 1.0, "weak": 0.2}
    assert edit("c1", weak, "nothing").count("\n- ") == 2
    assert edit("c2", weak, "strong") == ""
    # One that is good enough to lead comes with its reason.
    context = edit("c3", {"strong": 1.0, "middle": 0.9, "weak": 0.2}, "strong")
    assert context.startswith(f"{qm.FRAME}\n- Note middle. It has a reason.")
    assert "Note strong" not in context
    assert "Note middle" in edit("c4", {"strong": 1.0, "middle": 0.9}, "nothing")
    assert "Note strong" in edit("c5", {"strong": 1.0, "middle": 0.9}, "middle")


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
    ((words,),) = db.execute("SELECT terms FROM held WHERE id = ?", (kept,))
    assert {term for (term,) in db.execute("SELECT term FROM posts")} == set(words.split("\n"))
    assert db.execute("SELECT id FROM held").fetchall() == [(kept,)]


def test_notes_are_found_before_and_after_their_terms_are_folded_in(tmp_path: Path) -> None:
    texts = {"text": "Make frob_table skip widget_map rows."}
    store = _notes(tmp_path, texts, texts, texts)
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
    store = _notes(tmp_path, *[texts] * 12)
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
        out = saved.note("push_gate")
        # The file is the memory. The index catches up later.
        assert "saved a fix" in out["systemMessage"]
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
    return qm.handle("UserPromptSubmit", payload, str(box.data), log.append), "\n".join(log)


def test_recall_gives_up_at_its_deadline(saved: Sandbox, monkeypatch: pytest.MonkeyPatch) -> None:
    assert qm.RECALL_DEADLINE_S <= 0.2
    monkeypatch.setattr(qm, "RECALL_DEADLINE_S", -1.0)  # over before it starts
    assert _handle(saved, monkeypatch, prompt=_ASK) == (
        "",
        "quiet memory skipped UserPromptSubmit: TimeoutError",
    )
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


def test_a_save_is_announced_even_when_the_index_cannot_be_opened(saved: Sandbox) -> None:
    index = saved.index()
    shutil.rmtree(index.parent)
    index.mkdir(parents=True)  # SQLite cannot open a folder
    assert saved.ask() == ""
    assert "quiet memory skipped UserPromptSubmit: OperationalError" in saved.log()
    assert "saved a fix" in saved.note("push_gate")["systemMessage"]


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


# -- one project, one event, one writer ---------------------------------------------------------


def _wide_token() -> str:
    return "Example" + "12345"


def test_notes_stay_out_of_every_folder_mm_indexes() -> None:
    from memtomem.config import _default_memory_dirs

    notes = Path("~/.memtomem/quiet-memory")
    for folder in _default_memory_dirs():
        assert folder != notes and folder not in notes.parents and notes not in folder.parents


@pytest.mark.skipif(os.name == "nt", reason="needs links")
def test_an_edited_note_is_not_indexed_however_its_path_is_spelled(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    dispatcher = _load(_DISPATCHER)
    home, elsewhere = tmp_path / "home", tmp_path / "elsewhere"
    notes = home / ".memtomem/quiet-memory"
    for folder in (notes / "a", elsewhere, home / ".memtomem/quiet-memory-trash/x/a"):
        folder.mkdir(parents=True)
    (notes / "linked").symlink_to(elsewhere)  # a project's notes kept in another place
    (notes / "broken").symlink_to(tmp_path / "gone")
    (tmp_path / "short").symlink_to(notes)
    monkeypatch.setenv("HOME", str(home))
    indexed: list[str] = []

    def index(path: Path) -> None:
        payload = {"tool_name": "Edit", "tool_input": {"file_path": str(path)}}
        run = lambda mm, args, timeout: indexed.append(args[-1])  # noqa: E731
        dispatcher._post_tool_use(payload, "mm", run=run)

    index(notes / "a/note.md")
    index(home / ".memtomem/quiet-memory-trash/x/a/note.md")
    index(tmp_path / "short/a/note.md")
    index(notes / "linked/note.md")
    index(elsewhere / "note.md")
    assert indexed == []
    # What only looks like one is an ordinary file of a project.
    ordinary = [
        tmp_path / "repo/.memtomem/quiet-examples/demo.md",
        tmp_path / "repo/.memtomem/quiet-memory/demo.md",
        home / ".memtomem/quiet-notes.md",
    ]
    for path in ordinary:
        index(path)
    assert indexed == [str(path) for path in ordinary]


def test_an_edit_in_another_project_shows_nothing(saved: Sandbox, tmp_path: Path) -> None:
    other, linked = tmp_path / "other", tmp_path / "linked"
    other.mkdir()
    saved.git("init", "-q", cwd=other)
    saved.git("worktree", "add", "-q", str(linked))
    saved.ask()  # in its own project, so that the edit would match in every way
    path = "src/http_header.py"
    assert _edit(saved, path, _CODE, "x\n", session="s3", cwd=str(other)) == {}
    # A linked worktree is the same project.
    assert _edit(saved, path, _CODE, "x\n", session="s4", cwd=str(linked)) != {}


def test_a_folder_without_git_is_not_part_of_an_unrelated_project(
    box: Sandbox, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    plain, inside, outside = tmp_path / "plain", tmp_path / "plain/deep", tmp_path / "plainer"
    inside.mkdir(parents=True)
    outside.mkdir()
    monkeypatch.setenv("CLAUDE_PROJECT_DIR", str(plain))
    assert qm.find_project(str(inside))[1] == qm.find_project(str(plain))[1]
    assert qm.find_project(str(plain))[1] == os.path.realpath(plain)
    assert qm.find_project(str(outside))[1] == os.path.realpath(outside)


def test_a_prompt_with_a_secret_leaves_no_trace(saved: Sandbox) -> None:
    saved.note("push_gate", session="s2")
    saved.ask(_WEAK_ASK)
    folder = next((saved.data / "quiet/sessions/s2").glob("*/last-prompt")).parent
    before = sorted(path.name for path in folder.iterdir())
    assert saved.hook("UserPromptSubmit", "s2", prompt=f"password=parse_header. {_ASK}") == {}
    # The request before it does not count for later edits either.
    assert sorted(path.name for path in folder.iterdir()) == [
        name for name in before if name != "last-prompt"
    ]
    assert _BODY in saved.ask(session="s2")


def test_a_self_made_worktree_record_does_not_open_a_project(
    saved: Sandbox, tmp_path: Path
) -> None:
    outsider, record = tmp_path / "outsider", tmp_path / "record"
    outsider.mkdir()
    record.mkdir()
    (outsider / ".git").write_text(f"gitdir: {record}\n", encoding="utf-8")
    (record / "commondir").write_text(str(saved.repo / ".git"), encoding="utf-8")
    (record / "gitdir").write_text(str(outsider / ".git"), encoding="utf-8")
    assert qm.find_project(str(outsider))[1] == os.path.realpath(outsider)


@pytest.mark.parametrize("label", ["**password**", "`pwd`"])
def test_a_secret_that_appears_once_marks_are_removed_is_not_saved(
    box: Sandbox, label: str
) -> None:
    box.commit("a.py", _CODE, _SUBJECT, f"The cause was {label}={_wide_token()} in take_lock.py.")
    assert box.committed() == {}
    assert box.files() == []


def test_a_hand_written_secret_is_never_shown_listed_or_indexed(saved: Sandbox) -> None:
    folder = saved.files()[0].parent
    note = folder / "mine.md"
    note.write_text("frob_table and widget_map live in frob_table.py.\n", encoding="utf-8")
    ask = "frob_table and widget_map in frob_table.py"
    assert "widget_map" in saved.ask(ask, session="a1")
    note.write_text(
        f"frob_table and widget_map: {_fake_token()} in frob_table.py", encoding="utf-8"
    )
    assert saved.ask(ask, session="a2") + saved.ask(ask, session="a3") == ""
    assert _fake_token() not in saved.run("list")
    store = qm.open_store(folder, saved.index())
    assert _holders(store, "n:frob_table") == set()
    assert len(_holders(store, "n:parse_header")) == 1  # the other note is still there
    store.close()


def test_a_secret_in_the_front_matter_of_a_note_is_not_listed(saved: Sandbox) -> None:
    secret = "password" + "=Example123"
    note = saved.files()[0].parent / "mine.md"
    note.write_text(f'---\nsource: "{secret}"\n---\nA plain note.\n', encoding="utf-8")
    listed = saved.run("list")
    assert "looks like a secret" in listed and "Example123" not in listed
    assert "source: hidden" in listed and "added by hand" not in listed
    assert "Example123" not in saved.run("undo", "mine")
    assert not note.exists()


def test_undo_by_id_and_history_stay_in_one_project(saved: Sandbox, tmp_path: Path) -> None:
    other = tmp_path / "other"
    other.mkdir()
    saved.git("init", "-q", cwd=other)
    # The same commit in two clones.
    saved.note("frob_table", session="s5")
    (ours,) = [p for p in saved.files() if "frob_table" in p.read_text(encoding="utf-8")]
    theirs = ours.parent.parent / qm.project_name(os.path.realpath(other)) / ours.name
    theirs.parent.mkdir()
    shutil.copy(ours, theirs)
    # Shown in the other project, in a session that then moves here: a separate record.
    ask = "why is frob_table.py so slow, is frob_table the cause?"
    assert saved.hook("UserPromptSubmit", "s6", prompt=ask, cwd=str(other)) != {}
    assert saved.run("list").count("never shown") == 2
    assert "frob_table" in saved.ask(ask, session="s6")
    assert "Undone: 1 memory" in saved.run("undo", ours.stem)
    assert [p.name for p in saved.files()].count(ours.name) == 1
    assert "Undone: 1 memory" in saved.run("undo", ours.stem, "all")
    assert ours.name not in [p.name for p in saved.files()]


def test_a_memory_command_leaves_the_last_request_in_place(saved: Sandbox) -> None:
    saved.ask(_WEAK_ASK)
    (state,) = (saved.data / "quiet/sessions/s2").glob("*/last-prompt")
    before = state.read_text(encoding="utf-8")
    saved.ask("/memtomem-automation:undo the parse_header one in http_header.py")
    assert state.read_text(encoding="utf-8") == before


def test_undo_last_takes_back_exactly_one_event(box: Sandbox) -> None:
    box.note("push_gate")
    box.commit("a.py", _CODE, _SUBJECT, _BODY)
    box.commit("b.py", _CODE, "fix: release the lock file on exit", _BODY)
    box.committed(command="git commit -m x && git commit -m y")
    # The same second and session for all three, as in a quick exchange.
    for path in box.files():
        raw = path.read_text(encoding="utf-8")
        path.write_text(re.sub(r'saved: ".*"', 'saved: "2026-01-01T00:00:00Z"', raw), "utf-8")
    assert "Undone: 2 memories" in box.run("undo")
    (left,) = box.files()
    assert "push_gate" in left.read_text(encoding="utf-8")


@pytest.mark.parametrize("role", ["COMMITTER", "AUTHOR"])
@pytest.mark.parametrize("own_first", [False, True])
def test_a_commit_under_another_name_is_not_saved(box: Sandbox, own_first: bool, role: str) -> None:
    if own_first:  # which leaves the configured name on record
        box.commit("z.py", _CODE, _SUBJECT, _BODY)
        box.committed()
        assert "Undone: 1 memory" in box.run("undo")
    box.env[f"GIT_{role}_EMAIL"] = "bot@example.invalid"
    box.commit("a.py", _CODE, _SUBJECT, _BODY)
    del box.env[f"GIT_{role}_EMAIL"]
    if role == "AUTHOR":  # which keeps the other person's name and message
        box.git("commit", "-q", "--amend", "--no-edit")
    printed = _reply(f"[main {box.git('rev-parse', '--short', 'HEAD')}] x")
    assert box.committed(tool_response=printed) == {}
    assert box.files() == []


def test_a_changed_identity_counts_at_once(box: Sandbox) -> None:
    box.commit("a.py", _CODE, _SUBJECT, _BODY)
    box.committed()
    assert len(box.files()) == 1
    box.commit("b.py", _CODE, "fix: release the lock file on exit", _BODY)
    printed = _reply(f"[main {box.git('rev-parse', '--short', 'HEAD')}] x")
    box.git("config", "user.email", "work@example.invalid")
    assert box.committed(tool_response=printed) == {}


def _store(box: Sandbox) -> object:
    store = qm.open_store(box.home / "store")
    store.trash = str(box.home / "trash")
    return store


def test_a_save_never_replaces_a_note_and_waits_only_briefly(box: Sandbox) -> None:
    store = _store(box)
    with qm.locked(store.folder, 0):
        start = time.monotonic()
        assert store.save("note-1", {}, "a note about frob_table") is None
        assert time.monotonic() - start < 2
    target, source = box.home / "store/note-2.md", box.home / "new"
    target.write_text("mine", encoding="utf-8")
    source.write_text("theirs", encoding="utf-8")
    assert qm._place(str(source), str(target)) is False
    assert target.read_text(encoding="utf-8") == "mine"


def test_the_index_is_in_step_only_when_it_holds_every_file(box: Sandbox) -> None:
    store = _store(box)
    store.save("note-1", {}, "a note about frob_table")
    assert store._synced(store._connect())
    real = store._put

    # Another writer adds a file after this one looked, and fails to index it.
    def intrude(*args: object) -> None:
        real(*args)
        (box.home / "store/other.md").write_text("widget_map note", encoding="utf-8")

    store._put = intrude
    store.save("note-2", {}, "a note about gadget_list")
    store._put = real
    assert not store._synced(store._connect())
    store.sync()
    assert store._synced(store._connect())
    assert store._connect().execute("SELECT count(*) FROM memory").fetchone() == (3,)
    store.close()


@pytest.mark.skipif(os.name == "nt", reason="needs links and pipes")
def test_links_pipes_and_huge_files_neither_block_nor_hide_the_rest(
    box: Sandbox, tmp_path: Path
) -> None:
    store = _store(box)
    folder = box.home / "store"
    folder.mkdir()
    outside = tmp_path / "outside.md"
    outside.write_text("frob_table from outside", encoding="utf-8")
    (folder / "a.md").symlink_to(tmp_path / "gone")
    (folder / "b.md").symlink_to(outside)
    os.mkfifo(folder / "c.md")
    (folder / "d.md").write_text("frob_table " * 20_000, encoding="utf-8")
    (folder / "z.md").write_text("frob_table and widget_map", encoding="utf-8")
    store.sync()
    assert len(_holders(store, "n:frob_table")) == 1
    assert store._synced(store._connect())
    store.close()


def test_a_scan_that_could_not_see_a_file_does_not_forget_it(
    box: Sandbox, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = _store(box)
    store.save("note-1", {}, "a note about frob_table")
    db = store._connect()
    db.execute("DELETE FROM meta WHERE k = 'folder'")

    class Entry:
        name = "note-1.md"

        def stat(self, **_: object) -> os.stat_result:
            raise PermissionError

    class Listing(list):
        def __enter__(self) -> Listing:
            return self

        def __exit__(self, *_: object) -> None:
            pass

    monkeypatch.setattr(qm.os, "scandir", lambda path: Listing([Entry()]))
    store.sync()
    assert db.execute("SELECT count(*) FROM memory").fetchone() == (1,)
    assert not store._synced(db)
    store.close()


def test_a_failed_reindex_keeps_the_old_row_whole(box: Sandbox) -> None:
    store = _store(box)
    store.save("note-1", {}, "a note about frob_table")
    db = store._connect()
    before = db.execute("SELECT * FROM memory").fetchall()
    (box.home / "store/note-1.md").write_text("widget_map now", encoding="utf-8")
    db.execute(
        "CREATE TEMP TRIGGER stop AFTER INSERT ON memory BEGIN SELECT RAISE(ABORT, 'x'); END"
    )
    qm._reindex(store, "note-1.md")
    assert db.execute("SELECT * FROM memory").fetchall() == before
    assert len(_holders(store, "n:frob_table")) == 1
    store.close()


def test_a_read_that_failed_is_tried_again_and_an_excluded_file_is_not(
    box: Sandbox, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = _store(box)
    store.save("note-1", {}, "a note about frob_table")
    folder = box.home / "store"
    (folder / "new.md").write_text("a note about widget_map", encoding="utf-8")
    (folder / "huge.md").write_text("frob_table " * 20_000, encoding="utf-8")
    (folder / "note-1.md").write_text("a longer note about frob_table", encoding="utf-8")
    read = store.read
    monkeypatch.setattr(store, "read", lambda name: None)
    store.sync()
    asked: list[str] = []
    monkeypatch.setattr(store, "read", lambda name: asked.append(name) or read(name))
    store.sync()
    assert sorted(asked) == ["new.md", "note-1.md"]
    assert len(_holders(store, "n:widget_map")) == len(_holders(store, "w:longer")) == 1
    store.sync()
    assert len(asked) == 2
    store.close()


def test_a_note_never_answers_for_the_one_whose_row_it_took(
    box: Sandbox, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = _store(box)
    folder = box.home / "store"
    store.save("note-1", {}, "a note about frob_table and widget_map")
    match = qm._match_prompt

    # Another session replaces the note between the match and the reading of its file.
    def interrupted(*args: object) -> object:
        found = match(*args)
        (folder / "note-1.md").unlink()
        (folder / "note-2.md").write_text("the weather in Seoul", encoding="utf-8")
        other = qm.open_store(folder)
        other.update(["note-1.md", "note-2.md"])
        other.close()
        return found

    monkeypatch.setattr(qm, "_match_prompt", interrupted)
    assert qm.recall(store, prompt="frob_table and widget_map") == []
    store.close()


def test_a_save_is_announced_when_the_session_record_cannot_be_written(box: Sandbox) -> None:
    (box.data / "quiet").mkdir()
    (box.data / "quiet/sessions").write_text("not a folder", encoding="utf-8")
    assert "saved a fix" in box.note("push_gate")["systemMessage"]


def test_one_very_long_word_does_not_hold_the_prompt() -> None:
    start = time.perf_counter()
    assert qm._paths_in("a" * 60_000 + " see src/app.py and Makefile.am.") == [
        "src/app.py",
        "Makefile.am",
    ]
    assert time.perf_counter() - start < 1


@pytest.mark.skipif(os.name == "nt", reason="needs a shell script")
def test_a_stuck_git_is_given_up(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    fake = tmp_path / "git"
    fake.write_text("#!/bin/sh\nsleep 20\n", encoding="utf-8")
    fake.chmod(0o755)
    monkeypatch.setenv("PATH", f"{tmp_path}{os.pathsep}{os.environ['PATH']}")
    assert qm.GIT_DEADLINE_S <= 5  # of the hook's 12 seconds, for all its git calls together
    start = time.monotonic()
    assert qm.read_commit(str(tmp_path), "0" * 40, start + 0.2) is None
    assert time.monotonic() - start < 10


def test_a_partial_clone_is_not_completed_over_the_network(
    box: Sandbox, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    for value in ("first", "second"):
        box.commit("a.py", f"{value}_value = 1\n", f"fix: the cause was {value}_value")
    box.git("config", "uploadpack.allowFilter", "true")
    clone, url = tmp_path / "clone", box.repo.as_uri()
    box.git("clone", "-q", "--no-checkout", "--filter=blob:none", url, str(clone), cwd=tmp_path)

    def missing() -> int:
        return box.git("rev-list", "--objects", "--all", "--missing=print", cwd=clone).count("?")

    if not missing():
        pytest.skip("this git made a full clone")
    version = [int(part) for part in re.findall(r"\d+", box.git("--version"))[:2]]
    if version < [2, 45]:
        pytest.skip("this git does not know GIT_NO_LAZY_FETCH")
    before = missing()
    sha = box.git("rev-parse", "HEAD", cwd=clone)
    for name in [name for name in os.environ if name.startswith("GIT_")]:
        monkeypatch.delenv(name)
    assert qm.read_commit(str(box.repo), sha, time.monotonic() + 60)
    # The message alone could be read, but not whether a changed line holds a secret.
    assert qm.read_commit(str(clone), sha, time.monotonic() + 60) is None
    assert missing() == before


def test_git_that_fails_after_printing_gives_nothing(tmp_path: Path) -> None:
    assert qm._git(str(tmp_path), ["--version"], 4096, time.monotonic() + 60)
    # Prints a line on stdout and ends with 1.
    arguments = ["-c", "alias.x=!echo part; exit 1", "x"]
    assert qm._git(str(tmp_path), arguments, 4096, time.monotonic() + 60) is None


@pytest.mark.parametrize("switch", ["true", "false"])
@pytest.mark.parametrize("encoding", ["cp1252", "cp949", "ascii"])
def test_a_payload_is_utf8_whatever_the_console_encoding_is(
    box: Sandbox, switch: str, encoding: str
) -> None:
    text = "한글_이름 broke the à_table lookup"
    code = f"""
import sys
sys.path.insert(0, {str(_PLUGIN / "bin")!r})
import hook_dispatch
read = hook_dispatch._read_payload
hook_dispatch._read_payload = lambda: seen.append(read()) or seen[0]
seen = []
sys.argv = ["hook", "PostToolUse"]
print(hook_dispatch.main(), ascii(seen[0] and seen[0]["text"]))
"""
    box.env.update(
        CLAUDE_PLUGIN_OPTION_QUIET_MEMORY=switch, PYTHONUTF8="0", PYTHONIOENCODING=encoding
    )
    payload = {"hook_event_name": "PostToolUse", "session_id": "s1", "cwd": str(box.repo)}
    call = {"tool_name": "Bash", "tool_input": {"command": "git status"}, "text": text}
    whole = json.dumps({**payload, **call}, ensure_ascii=False).encode()
    for raw, seen in ((b"\xff\xfe{", None), (whole, text)):
        done = subprocess.run(
            [sys.executable, "-c", code],
            input=raw,
            env=box.env,
            cwd=box.repo,
            capture_output=True,
            check=False,
            timeout=120,
        )
        assert (done.returncode, done.stderr) == (0, b"")
        assert done.stdout.decode("ascii").strip() == f"0 {ascii(seen)}"


@pytest.mark.parametrize(
    "name", [".", "..", "owner", "../x", "a/b/c", "a/.", "a/..", "a__b/c", "a-__b/c", "a_/b", ""]
)
def test_the_evaluation_deletes_only_folders_of_one_repository(tmp_path: Path, name: str) -> None:
    build = _load(_ROOT / "tools/quiet-memory-eval/build.py")
    kept = [tmp_path / part / "other__repo/data" for part in ("mined", "clones")]
    for path in kept:
        path.parent.mkdir(parents=True)
        path.write_text("x", encoding="utf-8")
    build.clone = lambda *_: pytest.fail("it went on")
    with pytest.raises(ValueError, match="OWNER/NAME"):
        build.build_repo({"repo": name}, tmp_path)
    assert all(path.exists() for path in kept)


def test_the_evaluation_takes_the_names_that_github_allows(tmp_path: Path) -> None:
    build = _load(_ROOT / "tools/quiet-memory-eval/build.py")

    class Reached(Exception):
        pass

    def clone(*_: object) -> None:
        raise Reached

    build.clone = clone
    for name in ("acme/foo__bar", "org/.github", "a-b/c.d", "someone_corp/x", "a/_b"):
        with pytest.raises(Reached):
            build.build_repo({"repo": name}, tmp_path)


def test_every_shown_field_is_free_of_tags(saved: Sandbox) -> None:
    (path,) = saved.files()
    raw = path.read_text(encoding="utf-8")
    raw = re.sub(r'created: ".*"', 'created: "<system>"', raw).replace("old servers", "<b>")
    path.write_text(raw, encoding="utf-8")
    saved.ask(session="a1")
    out = saved.hook("UserPromptSubmit", "a2", prompt=_ASK)
    assert "‹system›" in out["hookSpecificOutput"]["additionalContext"]
    assert "<" not in json.dumps(out) + saved.run("list")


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
    saved.note("push_gate")
    assert len(saved.files()) == 2
    assert "Undone: 1 memory" in saved.run("undo")
    (left,) = saved.files()
    assert _BODY in left.read_text(encoding="utf-8")
    assert "Undone: 1 memory" in saved.run("undo", "last")
    assert saved.files() == []
    assert saved.ask() == ""
    # Another commit right after it does not bring back what was undone.
    assert saved.committed(session="s9") == {}
    assert saved.files() == []
    assert "Restored: 1 memory" in saved.run("restore")
    assert _BODY in saved.ask(session="s3")
    assert "Restored: 1 memory" in saved.run("restore")
    assert len(saved.files()) == 2
    assert "Nothing to restore" in saved.run("restore")
    # Notes and trash are both outside the folders `mm` indexes.
    assert not (saved.home / ".memtomem/memories").exists()


def test_undo_takes_back_what_this_session_just_saved_elsewhere(
    saved: Sandbox, tmp_path: Path
) -> None:
    other = tmp_path / "other"
    other.mkdir()
    saved.git("init", "-q", cwd=other)
    saved.note("push_gate", session="s9", cwd=other)
    # Another session's save in another project is not this session's to undo.
    saved.commit("b.py", _CODE, "fix: release the lock file on exit", _BODY, cwd=other)
    saved.committed(command=f'git -C "{other}" commit -m x')
    assert len(saved.files()) == 3
    undone = saved.run("undo")
    assert "release the lock file" in undone and "Undone: 1 memory" in undone
    assert _SUBJECT in saved.run("undo")
    assert "Nothing to undo" in saved.run("undo")
    assert len(saved.files()) == 1


@pytest.mark.parametrize("command", ["undo", "restore"])
def test_undo_and_restore_wait_for_a_busy_index_and_say_when_it_stayed_busy(
    saved: Sandbox, monkeypatch: pytest.MonkeyPatch, command: str
) -> None:
    index = saved.index()
    if command == "restore":
        saved.run("undo")
    monkeypatch.setenv("HOME", str(saved.home))
    monkeypatch.setenv("USERPROFILE", str(saved.home))
    db = sqlite3.connect(index, isolation_level=None, check_same_thread=False)

    def run() -> str:
        if command == "undo":
            project = qm.find_project(str(saved.repo))[1]
            return qm.command_undo(str(saved.data), project, "s1", [])
        return qm.command_restore(str(saved.data))

    db.execute("BEGIN IMMEDIATE")
    timer = threading.Timer(0.3, lambda: db.execute("ROLLBACK"))
    timer.start()
    assert "index was busy" not in run()
    timer.join()
    saved.run("restore" if command == "undo" else "undo")
    monkeypatch.setattr(qm, "INDEX_WAIT_S", 0.05)
    db.execute("BEGIN IMMEDIATE")
    try:
        assert "index was busy" in run()
        if command == "undo":
            assert saved.ask(session="s5") == ""
    finally:
        db.execute("ROLLBACK")
        db.close()
    assert (_BODY in saved.ask(session="s6")) is (command == "restore")


@pytest.mark.parametrize("folded", [False, True])
def test_undo_leaves_no_words_in_the_index_file(saved: Sandbox, folded: bool) -> None:
    index, folder = saved.index(), saved.files()[0].parent
    if folded:
        store = qm.open_store(folder, index)
        store.sync()
        store.close()

    def words() -> set[str]:
        raw = b"".join(path.read_bytes() for path in index.parent.iterdir())
        return {word for word in ("parse_header", "crash", "latin") if word.encode() in raw}

    assert words() == {"parse_header", "crash", "latin"}
    assert "Undone: 1 memory" in saved.run("undo")
    assert words() == set()


def test_the_last_undo_is_the_one_restored_across_a_full_second(
    saved: Sandbox, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("HOME", str(saved.home))
    monkeypatch.setenv("USERPROFILE", str(saved.home))
    saved.note("push_gate")
    times = iter([1_800_000_000_999_999_999, 1_800_000_001_000_000_001])
    monkeypatch.setattr(qm.time, "time_ns", lambda: next(times))
    first, second = saved.files()
    for path in (first, second):
        qm.move_to_trash([(str(path.parent), path.name)], "undo")
    assert "Restored: 1 memory" in qm.command_restore(str(saved.data))
    assert saved.files() == [second]


def test_undo_a_session_a_note_or_everything(saved: Sandbox, tmp_path: Path) -> None:
    saved.note("push_gate", session="s5")
    saved.note("lint_gate", session="s5")
    assert "Undone: 2 memories" in saved.run("undo", "session", session="s5")
    (left,) = saved.files()
    assert "Nothing to undo" in saved.run("undo", "note-unknown")
    assert len(saved.files()) == 1
    assert "Undone: 1 memory" in saved.run("undo", left.stem)
    saved.run("restore")
    other = tmp_path / "other"
    other.mkdir()
    saved.git("init", "-q", cwd=other)
    saved.note("rebase_gate", session="s6", cwd=other)
    assert len(saved.files()) == 2
    undone = saved.run("undo", "all")
    assert "Undone: 2 memories" in undone and "- 1 in other projects" in undone
    # Claude reads the result, and this conversation is not about the other project.
    assert _SUBJECT in undone and "rebase_gate" not in undone
    assert saved.files() == []


def test_the_commands_run_the_bundled_script_and_only_the_user_starts_them() -> None:
    readme = (_PLUGIN / "README.md").read_text(encoding="utf-8")
    # What a clean checkout holds: `skills/memories` was once hidden by an ignore rule.
    listed = subprocess.run(
        ["git", "ls-files", "--cached", "--others", "--exclude-standard", "--", "skills"],
        cwd=_PLUGIN,
        capture_output=True,
        check=True,
        text=True,
    ).stdout.split()
    named = set(re.findall(r"^/memtomem-automation:(\w+)", readme, re.MULTILINE))
    assert {f"skills/{name}/SKILL.md" for name in named} == set(listed)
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


def test_the_readme_lists_the_files_whose_changes_are_not_read(tmp_path: Path) -> None:
    readme = " ".join((_PLUGIN / "README.md").read_text(encoding="utf-8").split())
    listed = re.search(r"It does not cover (.+?), or changes beyond", readme)
    assert listed
    names = [name.replace("*", "x") for name in re.findall(r"`([^`]+)`", listed.group(1))]
    assert "npm-shrinkwrap.json" in names and "x.lock" in names
    for name in names:
        assert re.search(qm._LOCK_FILE, f"deep/{name}"), name


def test_the_readme_says_which_words_of_a_prompt_are_kept() -> None:
    readme = " ".join((_PLUGIN / "README.md").read_text(encoding="utf-8").split())
    assert "Nothing you type is saved" not in readme
    assert "up to three matching words of your prompt" in readme


def test_an_abbreviation_does_not_cut_a_sentence(tmp_path: Path) -> None:
    [memory] = qm.capture_commit(
        qm.open_store(tmp_path / "notes"),
        {
            "sha": "a" * 40,
            "time": 1,
            "subject": "Accept decimal waits by rounding up",
            "body": "The gateway sends the wait in seconds (e.g. '1.5'), which failed because "
            "int() raised. Whole numbers are unchanged.",
            "files": [{"path": "retry.py", "added": ["x = 1"], "removed": []}],
        },
    )
    assert memory.text == (
        "Accept decimal waits by rounding up. The gateway sends the wait in seconds "
        "(e.g. '1.5'), which failed because int() raised."
    )
