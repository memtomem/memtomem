#!/usr/bin/env python3
"""Run the automation plugin's hook dispatcher under the interpreter that runs this script.

The plugin's hooks launch ``uv run --no-project python .../hook_dispatch.py <Event>`` with no
interpreter requested, so uv uses the first one it finds, which can be a system Python older
than the 3.12 this monorepo targets. CI runs this script with ``uv run --no-project --python
3.8``, the oldest Python the dispatcher promises to start on; the suite runs it on its own
interpreter. Every event goes through the dispatcher as a child process against a fake ``mm``.
Standard library only, and written to run on Python 3.8.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shlex
import subprocess
import sys
import tempfile
import time
from pathlib import Path

_DISPATCHER = Path("packages/memtomem-claude-automation-plugin/bin/hook_dispatch.py")
_QUIET_LAUNCH = """import runpy
import sys

sys.path.insert(0, {bin!r})
import quiet_memory

quiet_memory.RECALL_DEADLINE_S = 600.0
quiet_memory.GIT_DEADLINE_S = quiet_memory.DIFF_DEADLINE_S = 60.0
quiet_memory.PUBLISH_WAIT_S = quiet_memory.COMMIT_LOCK_WAIT_S = 60.0
sys.argv[0] = {dispatcher!r}
runpy.run_path(sys.argv[0], run_name="__main__")
"""
_FAKE_MM = """import json
import os
import sys
from pathlib import Path

with Path(os.environ["FAKE_MM_LOG"]).open("a", encoding="utf-8") as handle:
    handle.write(json.dumps(sys.argv[1:]) + "\\n")
if sys.argv[1:] == ["--version"]:
    print("mm, version " + os.environ["FAKE_MM_VERSION"])
elif sys.argv[1:2] == ["search"]:
    if os.environ.get("FAKE_MM_SEARCH_FAIL"):
        print(sys.argv[2], file=sys.stderr)
        raise SystemExit(2)
    print("trusted memory context")
"""


class Scenario:
    """One isolated run: its own cwd, plugin data directory, PATH and fake ``mm`` log."""

    def __init__(self, dispatcher: Path, root: Path, *, with_mm: bool, mm_version: str) -> None:
        self.dispatcher = dispatcher
        self.script = dispatcher  # what a hook starts
        self.cwd = root / "cwd"
        self.data = root / "data"
        self.log = root / "mm.log"
        self._seen = 0
        self.cwd.mkdir()
        env = {
            k: v
            for k, v in os.environ.items()
            if not k.startswith(("FAKE_MM_", "CLAUDE_PLUGIN_OPTION_"))
        }
        env["CLAUDE_PLUGIN_DATA"] = str(self.data)
        env["FAKE_MM_LOG"] = str(self.log)
        env["FAKE_MM_VERSION"] = mm_version
        bin_dir = root / "bin"
        bin_dir.mkdir()
        if with_mm:
            script = root / "fake_mm.py"
            script.write_text(_FAKE_MM, encoding="utf-8")
            if os.name == "nt":
                launcher = bin_dir / "mm.bat"
                launcher.write_text(
                    f'@echo off\r\n"{sys.executable}" "{script}" %*\r\n', encoding="utf-8"
                )
                env["PATHEXT"] = f".BAT{os.pathsep}{env.get('PATHEXT', '')}"
            else:
                launcher = bin_dir / "mm"
                command = f"{shlex.quote(sys.executable)} {shlex.quote(str(script))}"
                launcher.write_text(f'#!/bin/sh\nexec {command} "$@"\n', encoding="utf-8")
                launcher.chmod(0o755)
            env["PATH"] = f"{bin_dir}{os.pathsep}{env.get('PATH', '')}"
        else:
            # Replaced, not prefixed: a developer's own ``mm`` must not be found.
            env["PATH"] = str(bin_dir)
        self.env = env

    def dispatch(self, event: str, stdin: str) -> str:
        """Run one hook; it must exit 0 with nothing on stderr. Returns stdout."""
        completed = subprocess.run(
            [sys.executable, str(self.script), event],
            input=stdin,
            env=self.env,
            cwd=self.cwd,
            capture_output=True,
            check=False,
            encoding="utf-8",  # what quiet memory writes, whatever the locale
            timeout=30,
        )
        assert completed.returncode == 0 and completed.stderr == "", (
            event,
            completed.returncode,
            completed.stderr,
        )
        return completed.stdout

    def event(self, event: str, **fields: object) -> str:
        return self.dispatch(event, json.dumps({"hook_event_name": event, **fields}))

    def calls(self) -> list:
        if not self.log.exists():
            return []
        return [json.loads(line) for line in self.log.read_text(encoding="utf-8").splitlines()]

    def new_calls(self) -> list:
        """The ``mm`` calls recorded since the previous ``new_calls()``."""
        calls = self.calls()
        fresh = calls[self._seen :]
        self._seen = len(calls)
        return fresh

    def hook_log(self) -> str:
        path = self.data / "hook.log"
        return path.read_text(encoding="utf-8") if path.exists() else ""


def _context(stdout: str, event: str) -> str:
    output = json.loads(stdout)["hookSpecificOutput"]
    assert output["hookEventName"] == event, output
    return output["additionalContext"]


def _core_version(dispatcher: Path) -> str:
    match = re.search(
        r'^CORE_VERSION = "([^"]+)"$', dispatcher.read_text(encoding="utf-8"), re.MULTILINE
    )
    assert match, f"no CORE_VERSION line in {dispatcher}"
    return match.group(1)


def run(dispatcher: Path, scratch: Path) -> None:
    version = _core_version(dispatcher)

    def scenario(name: str, *, with_mm: bool = True, mm_version: str = version) -> Scenario:
        root = scratch / name
        root.mkdir()
        return Scenario(dispatcher, root, with_mm=with_mm, mm_version=mm_version)

    # No ``mm`` on PATH: SessionStart prints the install hint; the other hooks skip and log.
    missing = scenario("missing", with_mm=False)
    hint = (
        "Install the optional automation dependency with "
        f"`uv tool install --python 3.12 memtomem=={version}`."
    )
    assert _context(missing.event("SessionStart"), "SessionStart") == hint
    assert missing.event("UserPromptSubmit", prompt="a prompt longer than twenty chars") == ""
    assert f"skipped UserPromptSubmit: compatible mm {version} not available" in missing.hook_log()

    # A compatible ``mm``: each event makes exactly the call the plugin promises, and no other.
    ok = scenario("compatible")
    assert ok.event("SessionStart") == ""
    assert ok.new_calls() == [["--version"]]
    prompt = "Find the old decision about the release train."
    assert _context(ok.event("UserPromptSubmit", prompt=prompt), "UserPromptSubmit") == (
        "trusted memory context"
    )
    assert ok.new_calls() == [["search", prompt, "--top-k", "3", "--format", "context"]]
    # Relative to the scenario's cwd, so a temp directory under an excluded name such as
    # ``.cache`` or ``build`` cannot make the dispatcher skip it.
    assert ok.event("PostToolUse", tool_name="Write", tool_input={"file_path": "notes.md"}) == ""
    assert ok.new_calls() == [["index", "--debounce-window", "5", "notes.md"]]
    assert ok.event("Stop") == ""
    assert ok.new_calls() == [["index", "--flush"]]

    # A failing search is logged with its status, never with the prompt.
    failing = scenario("failing-search")
    failing.env["FAKE_MM_SEARCH_FAIL"] = "1"
    private = "private prompt text that must not reach the hook log"
    assert failing.event("UserPromptSubmit", prompt=private) == ""
    assert "command search returned 2" in failing.hook_log(), failing.hook_log()
    assert private not in failing.hook_log()

    # Invalid stdin fails open without output and without calling ``mm``.
    invalid = scenario("invalid-input")
    assert invalid.dispatch("UserPromptSubmit", "not json") == ""
    assert "invalid input:" in invalid.hook_log(), invalid.hook_log()
    assert invalid.calls() == [], invalid.calls()

    # An ``mm`` of another version: SessionStart says so and later hooks do not call it.
    wrong = scenario("incompatible", mm_version="9.9.9")
    assert _context(wrong.event("SessionStart"), "SessionStart") == (
        f"memtomem automation requires mm {version}; found 9.9.9."
    )
    assert wrong.event("UserPromptSubmit", prompt="a prompt longer than twenty chars") == ""
    assert wrong.calls() == [["--version"]], wrong.calls()

    # A cached ``mm`` that cannot be launched goes through the runner's OSError handler.
    broken = scenario("unlaunchable", with_mm=False)
    not_executable = broken.cwd / "mm-not-executable"
    not_executable.write_text("not a program\n", encoding="utf-8")
    not_executable.chmod(0o644)
    broken.data.mkdir()
    (broken.data / "compat.json").write_text(
        json.dumps({"checked": True, "executable": str(not_executable), "version": version}),
        encoding="utf-8",
    )
    assert broken.event("UserPromptSubmit", prompt="a prompt longer than twenty chars") == ""
    assert "command search failed to run: " in broken.hook_log(), broken.hook_log()

    _run_quiet_memory(scenario("quiet"))


def _wait_for_calls(scene: Scenario, count: int) -> list:
    """The ``mm`` calls no hook waited for, once *count* have arrived."""
    calls: list = []
    until = time.monotonic() + 20
    while len(calls) < count and time.monotonic() < until:
        time.sleep(0.05)
        calls += scene.new_calls()
    return calls


def _run_quiet_memory(quiet: Scenario) -> None:
    """The switch turned on: save from each source, show once, undo. ``mm search`` never runs."""
    home = quiet.cwd.parent / "home"
    home.mkdir()
    for name in [n for n in quiet.env if n.startswith("GIT_")]:
        del quiet.env[name]
    quiet.env.update(HOME=str(home), USERPROFILE=str(home))
    quiet.env["CLAUDE_PLUGIN_OPTION_QUIET_MEMORY"] = "true"
    # A slow runner must still find the note, so this launcher lifts the time limits.
    launcher = quiet.cwd.parent / "launch.py"
    launcher.write_text(
        _QUIET_LAUNCH.format(dispatcher=str(quiet.dispatcher), bin=str(quiet.dispatcher.parent)),
        encoding="utf-8",
    )
    quiet.script = launcher
    here = {"cwd": str(quiet.cwd)}
    asked = _context(quiet.event("SessionStart", session_id="a", **here), "SessionStart")
    assert "Saved for later:" in asked, asked
    assert quiet.new_calls() == [["--version"]]

    code = 'def parse_header(raw_bytes):\n    return raw_bytes.decode("latin-1").split(":")\n'
    (quiet.cwd / "http_header.py").write_text(code, encoding="utf-8")
    reason = "UTF-8 crashed because of old servers."
    identity = ["-c", "user.name=T", "-c", "user.email=t@example.invalid"]
    message = ["-m", "fix: decode headers as latin-1", "-m", reason]
    for args in (["init", "-q"], ["add", "."], [*identity, "commit", "-q", *message]):
        subprocess.run(["git", *args], cwd=quiet.cwd, env=quiet.env, check=True)
    for key, value in (("name", "T"), ("email", "t@example.invalid")):
        subprocess.run(
            ["git", "config", f"user.{key}", value], cwd=quiet.cwd, env=quiet.env, check=True
        )
    call = {"tool_name": "Bash", "tool_input": {"command": "git commit -q -m x"}}
    commit = {**call, "duration_ms": 5000, **here}
    saved = json.loads(quiet.event("PostToolUse", session_id="a", **commit))
    assert "saved a fix from the commit" in saved["systemMessage"], saved
    assert "hookSpecificOutput" not in saved, saved
    done = {"last_assistant_message": "The root cause was a stale lock in `take_lock`.", **here}
    assert quiet.event("Stop", session_id="a", **done) == ""
    files = sorted((home / ".memtomem" / "quiet-memory").glob("*/*.md"))
    assert len(files) == 1, files
    assert _wait_for_calls(quiet, 1) == [["index", "--flush"]]  # and never the notes

    settled = "Done.\n\nSaved for later: retry_limit in retry.py stays at 3, or shutdown hangs."
    said = quiet.event("Stop", session_id="a", last_assistant_message=settled, **here)
    assert "saved a decision from the conversation" in json.loads(said)["systemMessage"], said
    assert _wait_for_calls(quiet, 1) == [["index", "--flush"]]

    ask = {"prompt": "parse_header in http_header.py returns the wrong accents", **here}
    shown = quiet.event("UserPromptSubmit", session_id="b", **ask)
    assert reason in _context(shown, "UserPromptSubmit"), shown
    assert "because the prompt mentions" in json.loads(shown)["systemMessage"], shown
    assert quiet.event("UserPromptSubmit", session_id="b", **ask) == ""
    edit = {"file_path": str(quiet.cwd / "http_header.py"), "old_string": code, "new_string": "x"}
    shown = quiet.event("PostToolUse", session_id="c", tool_name="Edit", tool_input=edit, **here)
    assert reason in _context(shown, "PostToolUse"), shown
    calls = _wait_for_calls(quiet, 1)
    assert calls == [["index", "--debounce-window", "5", edit["file_path"]]], calls
    assert quiet.event("Stop", session_id="c", **here) == ""
    assert _wait_for_calls(quiet, 1) == [["index", "--flush"]]

    def command(*args: str) -> str:
        script = quiet.dispatcher.with_name("quiet_memory.py")
        completed = subprocess.run(
            [sys.executable, str(script), "--data", str(quiet.data), *args],
            env=quiet.env,
            cwd=quiet.cwd,
            capture_output=True,
            check=False,
            timeout=30,
        )
        assert completed.returncode == 0 and completed.stderr == b"", completed.stderr
        return completed.stdout.decode("utf-8")

    assert "2 saved memories" in command("list")
    assert "Undone: 2 memories" in command("undo", "all")
    assert quiet.event("UserPromptSubmit", session_id="d", **ask) == ""
    assert "Restored: 2 memories" in command("restore")
    assert reason in quiet.event("UserPromptSubmit", session_id="d", **ask)
    assert quiet.hook_log() == "", quiet.hook_log()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--repo-root", type=Path, default=Path(__file__).resolve().parents[1])
    args = parser.parse_args(argv)
    if sys.flags.optimize:
        # Every check, and every hook run inside one, is an ``assert``: -O would skip them all.
        print("automation dispatcher smoke: refusing to run with -O or PYTHONOPTIMIZE set")
        return 2
    dispatcher = args.repo_root.resolve() / _DISPATCHER
    with tempfile.TemporaryDirectory() as scratch:
        run(dispatcher, Path(scratch))
    print(f"automation dispatcher smoke ok on Python {sys.version.split()[0]}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
