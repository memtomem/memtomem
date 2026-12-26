"""Run the person's own coding agent as a plain text-in, text-out reader.

``mm backfill`` needs a model but memtomem ships without one, so it borrows the agent
that is already installed and signed in. The agent gets no tools, no project settings
and an empty working directory: history is written by many hands, and text in it must
not be able to make the agent do anything.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import tempfile
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Protocol

from memtomem.errors import ConfigError

AGENTS = ("claude", "codex")
CALL_TIMEOUT_S = 420
_RETRY_WAITS_S = (3.0, 12.0)
#: Set for the child so a person's hooks can tell this from their own session.
CHILD_ENV = "MEMTOMEM_BACKFILL_CHILD"


@dataclass(frozen=True)
class Answer:
    text: str
    tokens_in: int = 0
    tokens_out: int = 0


class AgentCallError(RuntimeError):
    """One call failed. ``fatal`` means the next one would fail the same way."""

    def __init__(self, message: str, *, fatal: bool = False) -> None:
        super().__init__(message)
        self.fatal = fatal


class Runner(Protocol):
    name: str

    def ask(
        self, system: str, prompt: str, *, careful: bool = False, files: Path | None = None
    ) -> Answer:
        """*careful*: use the agent's better model. *files*: a directory it may search and read."""
        ...


@dataclass
class Usage:
    """Totals over every call of a run, safe to add to from worker threads."""

    calls: int = 0
    failed: int = 0
    tokens_in: int = 0
    tokens_out: int = 0
    _lock: threading.Lock = field(default_factory=threading.Lock, repr=False)

    def add(self, answer: Answer | None) -> None:
        with self._lock:
            self.calls += 1
            if answer is None:
                self.failed += 1
            else:
                self.tokens_in += answer.tokens_in
                self.tokens_out += answer.tokens_out


def pick_agent(name: str = "auto") -> str:
    """The agent to use: *name*, or the first installed one for ``auto``."""
    if name != "auto":
        if name not in AGENTS:
            raise ConfigError(f"unknown agent {name!r}; use one of: auto, {', '.join(AGENTS)}")
        if shutil.which(name) is None:
            raise ConfigError(f"`{name}` is not on PATH.")
        return name
    for candidate in AGENTS:
        if shutil.which(candidate):
            return candidate
    raise ConfigError(
        "mm backfill reads your history with a coding agent you already use, and found none. "
        "Install and sign in to Claude Code or Codex CLI, then run it again."
    )


def make_runner(name: str, model: str | None = None) -> Runner:
    return CodexRunner(model) if name == "codex" else ClaudeRunner(model)


@contextmanager
def _directory(files: Path | None) -> Iterator[str]:
    if files is not None:
        yield str(files)
        return
    with tempfile.TemporaryDirectory(prefix="mm-backfill-") as empty:
        yield empty


def _child_env() -> dict[str, str]:
    env = dict(os.environ)
    env[CHILD_ENV] = "1"
    # Without this, ``claude`` started inside a Claude Code session refuses or nests.
    env.pop("CLAUDECODE", None)
    return env


def _run(argv: list[str], prompt: str, cwd: str) -> subprocess.CompletedProcess[str]:
    try:
        return subprocess.run(
            argv,
            check=False,
            input=prompt,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            cwd=cwd,
            env=_child_env(),
            timeout=CALL_TIMEOUT_S,
        )
    except subprocess.TimeoutExpired as exc:
        raise AgentCallError(f"{Path(argv[0]).name} did not answer in {CALL_TIMEOUT_S}s") from exc
    except OSError as exc:
        raise AgentCallError(f"could not start {Path(argv[0]).name}: {exc}", fatal=True) from exc


class ClaudeRunner:
    name = "claude"

    def __init__(self, model: str | None = None) -> None:
        self.model = model or "haiku"
        #: A model the person named is used for everything.
        self.careful_model = model or "sonnet"

    def ask(
        self, system: str, prompt: str, *, careful: bool = False, files: Path | None = None
    ) -> Answer:
        argv = [
            shutil.which("claude") or "claude",
            "-p",
            "--model",
            self.careful_model if careful else self.model,
            "--output-format",
            "json",
            "--system-prompt",
            system,
            "--setting-sources",
            "",
            "--strict-mcp-config",
            "--disable-slash-commands",
            "--no-session-persistence",
        ]
        if files is None:
            # On the same history more thinking took three times as long and changed little.
            argv += ["--tools", "", "--effort", "low"]
        else:
            # Without a permission prompt to answer, these can read the working directory only.
            argv += ["--tools", "Read,Grep,Glob", "--effort", "medium", "--max-turns", "30"]
        with _directory(files) as cwd:
            done = _run(argv, prompt, cwd)
        try:
            data = json.loads(done.stdout)
        except ValueError:
            data = {}
        if not isinstance(data, dict):
            data = {}
        text = data.get("result")
        if done.returncode != 0 or data.get("is_error") or not isinstance(text, str):
            detail = (text or done.stderr or "no answer").strip().splitlines()[:1]
            message = detail[0][:200] if detail else "no answer"
            raise AgentCallError(f"claude: {message}", fatal=_is_sign_in(message))
        usage = data.get("usage") or {}
        return Answer(
            text,
            sum(
                int(usage.get(key) or 0)
                for key in (
                    "input_tokens",
                    "cache_creation_input_tokens",
                    "cache_read_input_tokens",
                )
            ),
            int(usage.get("output_tokens") or 0),
        )


class CodexRunner:
    name = "codex"

    def __init__(self, model: str | None = None) -> None:
        self.model = model

    def ask(
        self, system: str, prompt: str, *, careful: bool = False, files: Path | None = None
    ) -> Answer:
        with _directory(files) as cwd:
            argv = [
                shutil.which("codex") or "codex",
                "exec",
                "--skip-git-repo-check",
                "--ephemeral",
                "--ignore-user-config",
                "--sandbox",
                "read-only",
                "--json",
            ]
            if self.model:
                argv += ["--model", self.model]
            effort = "low" if files is None else "medium"
            argv += ["-c", f'model_reasoning_effort="{effort}"', "-"]
            done = _run(argv, f"{system}\n\n{prompt}", cwd)
        text, tokens_in, tokens_out, error = "", 0, 0, ""
        for line in done.stdout.splitlines():
            try:
                event = json.loads(line)
            except ValueError:
                continue
            if not isinstance(event, dict):
                continue
            item = event.get("item") or {}
            if event.get("type") == "item.completed" and item.get("type") == "agent_message":
                text = str(item.get("text") or "")
            elif event.get("type") == "turn.completed":
                usage = event.get("usage") or {}
                tokens_in += int(usage.get("input_tokens") or 0)
                tokens_out += int(usage.get("output_tokens") or 0)
            elif event.get("type") in ("error", "turn.failed"):
                error = str(event.get("message") or event.get("error") or "")
        if done.returncode != 0 or not text:
            message = (error or done.stderr.strip() or "no answer").splitlines()[0][:200]
            raise AgentCallError(f"codex: {message}", fatal=_is_sign_in(message))
        return Answer(text, tokens_in, tokens_out)


def _is_sign_in(message: str) -> bool:
    lowered = message.lower()
    return any(
        mark in lowered
        for mark in ("/login", "not logged in", "invalid api key", "unauthorized", "log in")
    )


def ask_with_retry(
    runner: Runner,
    system: str,
    prompt: str,
    usage: Usage,
    *,
    careful: bool = False,
    files: Path | None = None,
) -> Answer:
    """One call, tried again after a pause unless trying again cannot help."""
    waits = iter(_RETRY_WAITS_S)
    while True:
        try:
            answer = runner.ask(system, prompt, careful=careful, files=files)
        except AgentCallError as exc:
            usage.add(None)
            wait = None if exc.fatal else next(waits, None)
            if wait is None:
                raise
            time.sleep(wait)
            continue
        usage.add(answer)
        return answer


def json_objects(text: str) -> list[dict[str, object]]:
    """Every complete JSON object in *text*, whatever surrounds or follows it.

    A long answer can be cut off in its last object; the ones before it still count.
    """
    decoder = json.JSONDecoder(strict=False)
    found: list[dict[str, object]] = []
    at = text.find("{")
    while at != -1:
        try:
            value, end = decoder.raw_decode(text, at)
        except ValueError:
            at = text.find("{", at + 1)
            continue
        if isinstance(value, dict):
            found.append(value)
        at = text.find("{", end)
    return found
