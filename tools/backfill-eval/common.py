"""Shared parts of the backfill evaluation: git, cached agent calls, spend ledger."""

from __future__ import annotations

import fcntl
import hashlib
import json
import os
import re
import subprocess
import tempfile
import threading
import time
from collections import Counter
from contextlib import contextmanager
from pathlib import Path

# Questions and answers never live in this repository: the people building the
# feature read it.
DATA = Path(os.environ.get("BACKFILL_EVAL_DATA", "")).expanduser()
BUDGET_USD = float(os.environ.get("BACKFILL_EVAL_BUDGET", "15"))
MAX_PARALLEL = 8
# Past this load the machine is busy with other work, so only half the places are used.
BUSY_LOAD = 12.0

_ledger_lock = threading.Lock()


@contextmanager
def _slot():
    """One of ``MAX_PARALLEL`` places, shared by every process that uses this data folder."""
    folder = data_dir() / "slots"
    folder.mkdir(exist_ok=True)
    while True:
        places = MAX_PARALLEL if os.getloadavg()[0] < BUSY_LOAD else MAX_PARALLEL // 2
        for number in range(places):
            with (folder / str(number)).open("w") as handle:
                try:
                    fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError:
                    continue
                yield
                return
        time.sleep(0.2)


class OverBudget(RuntimeError):
    """The ledger reached ``BACKFILL_EVAL_BUDGET``."""


def data_dir() -> Path:
    if not os.environ.get("BACKFILL_EVAL_DATA"):
        raise SystemExit("Set BACKFILL_EVAL_DATA to a folder outside this repository.")
    return DATA


def repo_dir(split: str, name: str) -> Path:
    return data_dir() / split / name


def repo_names(split: str) -> list[str]:
    path = data_dir() / split / "repos.json"
    return [row["name"] for row in json.loads(path.read_text())]


def read_json(path: Path, default=None):
    return json.loads(path.read_text()) if path.exists() else default


def write_json(path: Path, value) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(f".{threading.get_ident()}.tmp")
    tmp.write_text(json.dumps(value, indent=1, ensure_ascii=False))
    tmp.replace(path)


def git(repo: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(repo), *args],
        capture_output=True,
        text=True,
        errors="replace",
        check=False,
    ).stdout


# --- agent calls -----------------------------------------------------------------------


def ledger_total() -> float:
    path = data_dir() / "ledger.jsonl"
    if not path.exists():
        return 0.0
    return sum(json.loads(line)["usd"] for line in path.read_text().splitlines())


# Runs a command in a private view of the file system: the clone is mounted read-only at a
# neutral path, and every place that holds questions, other clones or transcripts is empty.
_CELL = """
set -e
clone=$1 name=$2; shift 2
mount -t tmpfs none /mnt
mkdir "/mnt/$name"
mount --bind "$clone" "/mnt/$name"
mount -o remount,ro,bind "/mnt/$name"
for place in /tmp /home/user "$HOME/.claude/projects" "$HOME/.claude/file-history" \\
  "$BACKFILL_EVAL_DATA"; do
  if [ -d "$place" ]; then mount -t tmpfs none "$place"; fi
done
cd "/mnt/$name"
unset BACKFILL_EVAL_DATA
exec "$@"
"""
GIT_READS = " ".join(f"Bash(git {verb}:*)" for verb in ("log", "show", "blame", "grep", "diff"))


def ask(
    prompt: str,
    *,
    system: str,
    model: str,
    label: str,
    cache: Path,
    tree: Path | None = None,
    max_turns: int = 12,
    effort: str = "low",
    clone: Path | None = None,
    repeat: int = 1,
) -> dict:
    """Run one ``claude -p`` call and return ``{"text", "usd", ...}``.

    The reply is cached under ``cache`` by everything that shaped it, so a stopped run
    picks up where it was. With ``tree`` the agent may read files there and nowhere else;
    with ``clone`` it may also run read-only git, sealed off from the rest of the machine
    (Linux, as root). ``repeat`` asks the same thing afresh, to see how much answers vary.
    """
    shape = [prompt, system, model, str(tree or ""), max_turns, effort]
    if clone or repeat > 1:
        shape += [str(clone or ""), repeat]
    key = hashlib.sha256(json.dumps(shape).encode()).hexdigest()[:24]
    hit = cache / f"{key}.json"
    if hit.exists():
        return json.loads(hit.read_text())
    spent = ledger_total()
    if spent >= BUDGET_USD:
        raise OverBudget(f"spent ${spent:.2f} of ${BUDGET_USD:.2f}")
    command = [
        *("claude", "-p", "--model", model, "--effort", effort, "--output-format", "json"),
        *("--no-session-persistence", "--strict-mcp-config", "--setting-sources", ""),
        *("--permission-mode", "dontAsk", "--system-prompt", system),
    ]
    env = dict(os.environ)
    if clone is not None:
        command += ["--tools", "Read,Grep,Glob,Bash", "--allowedTools", GIT_READS]
        command += ["--restricted", "--max-turns", str(max_turns)]
        command = [
            *("unshare", "--mount", "--propagation", "private", "sh", "-c", _CELL, "cell"),
            *(str(clone), clone.parent.name, *command),
        ]
        env["GIT_OPTIONAL_LOCKS"] = "0"
    elif tree is None:
        command += ["--tools", ""]
        # One-shot prompts are never read back from the cache; writing it costs double.
        env["DISABLE_PROMPT_CACHING"] = "1"
    else:
        command += ["--tools", "Read,Grep,Glob", "--restricted", "--max-turns", str(max_turns)]
    out: dict = {}
    for attempt in range(3):
        with _slot(), tempfile.TemporaryDirectory() as empty:
            started = time.time()
            try:
                run = subprocess.run(
                    command,
                    input=prompt,
                    capture_output=True,
                    text=True,
                    cwd=str(tree or empty),
                    env=env,
                    timeout=300,
                    check=False,
                )
                out = json.loads(run.stdout)
            except (subprocess.TimeoutExpired, json.JSONDecodeError):
                out = {}
        usage = out.get("usage") or {}
        reply = {
            "text": out.get("result") or "",
            "usd": out.get("total_cost_usd") or 0.0,
            "tokens_in": sum(
                usage.get(name) or 0
                for name in (
                    "input_tokens",
                    "cache_creation_input_tokens",
                    "cache_read_input_tokens",
                )
            ),
            "tokens_out": usage.get("output_tokens") or 0,
            "turns": out.get("num_turns") or 0,
            "seconds": round(time.time() - started, 1),
            "end": out.get("subtype") or "failed",
            "refused": len(out.get("permission_denials") or []),
        }
        with _ledger_lock, (data_dir() / "ledger.jsonl").open("a") as ledger:
            row = {k: v for k, v in reply.items() if k != "text"}
            ledger.write(json.dumps({"label": label, "model": model, **row}) + "\n")
        # Running out of turns is a result (the arm failed to answer), not a fault.
        if out and (not out.get("is_error") or reply["end"] == "error_max_turns"):
            write_json(hit, reply)
            return reply
        time.sleep(5 * (attempt + 1))
    raise RuntimeError(f"{label}: agent call failed three times")


def ask_json(prompt: str, **kwargs) -> dict | list | None:
    """``ask`` for a reply that should be JSON; ``None`` when it is not."""
    text = ask(prompt, **kwargs)["text"]
    found = re.search(r"[\[{].*[\]}]", text, re.DOTALL)
    try:
        return json.loads(found.group(0)) if found else None
    except json.JSONDecodeError:
        return None


# --- keyword search over a source tree -------------------------------------------------

_WORD = re.compile(r"[A-Za-z][A-Za-z0-9]{2,}")
_CAMEL = re.compile(r"(?<=[a-z0-9])(?=[A-Z])")


def words(text: str) -> list[str]:
    found = []
    for word in _WORD.findall(text.replace("_", " ")):
        parts = _CAMEL.split(word)
        found.append(word.lower())
        if len(parts) > 1:
            found += [part.lower() for part in parts if len(part) > 2]
    return found


class TreeIndex:
    """BM25 over 30-line windows; finds where a tree may state a fact in its own words."""

    def __init__(self, tree: Path) -> None:
        self.windows: list[tuple[str, int, str]] = []
        self.postings: dict[str, list[tuple[int, int]]] = {}
        self.lengths: list[int] = []
        for path in sorted(tree.rglob("*")):
            if not path.is_file() or path.is_symlink() or path.stat().st_size > 1_000_000:
                continue
            raw = path.read_bytes()
            if b"\0" in raw[:4096]:
                continue
            lines = raw.decode("utf-8", "replace").splitlines()
            for start in range(0, max(1, len(lines)), 20):
                text = "\n".join(line[:300] for line in lines[start : start + 30])
                number = len(self.windows)
                counts = Counter(words(text))
                self.windows.append((str(path.relative_to(tree)), start + 1, text))
                self.lengths.append(sum(counts.values()))
                for word, count in counts.items():
                    self.postings.setdefault(word, []).append((number, count))
        self.mean = sum(self.lengths) / max(1, len(self.lengths))

    def search(self, query: str, limit: int) -> list[tuple[str, int, str]]:
        import math

        scores: Counter[int] = Counter()
        for word in set(words(query)):
            hits = self.postings.get(word, [])
            if not hits or len(hits) > len(self.windows) / 4:
                continue
            weight = math.log(1 + len(self.windows) / len(hits))
            for number, count in hits:
                norm = 0.3 + 0.9 * self.lengths[number] / self.mean
                scores[number] += weight * count * 2.2 / (count + norm)
        picked: list[tuple[str, int, str]] = []
        for number, _ in scores.most_common(limit * 4):
            path, line, text = self.windows[number]
            if all(p != path or abs(at - line) >= 30 for p, at, _ in picked):
                picked.append((path, line, text))
            if len(picked) == limit:
                break
        return picked


def squash(text: str) -> str:
    """Letters and digits only: compares quotes across comment markers and wrapping."""
    return re.sub(r"[^a-z0-9]+", "", text.lower())
