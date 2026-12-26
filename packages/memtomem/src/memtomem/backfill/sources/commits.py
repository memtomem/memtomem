"""Commits, and the pull requests that merge commits describe."""

from __future__ import annotations

import re
from collections import Counter
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path

from memtomem.backfill.model import SourceItem
from memtomem.backfill.sources.text import MAX_FILES, count_words, make_item, tidy, without_markup
from memtomem.backfill.tree import HistoryError, git

_BATCH = 4_000
_SHA = re.compile(r"\x01([0-9a-f]{40}(?:[0-9a-f]{24})?)")
_FIELDS = 6

_TRAILER = re.compile(
    r"^\s*(?:(?:co-authored-by|signed-off-by|reviewed-by|acked-by|tested-by|reported-by|"
    r"suggested-by|helped-by|approved-by|cc|claude-session|change-id|reviewed-on|"
    r"piperorigin-revid|git-svn-id|ghstack-source-id|pull-request-resolved|"
    r"differential revision|updated-dependencies|cr-[a-z-]+)\s*:.*"
    r"|(?:\U0001f916\s*)?generated (?:with|by) \[?claude code\b.*"
    r"|https://claude\.ai/code/\S*|-{5,})\s*$",
    re.IGNORECASE,
)
_PREFIX = r"^(?:\[[^\]]{1,40}\]\s*)?(?:(?:chore|build|ci|deps|fix|docs)(?:\([^)]*\))?!?:\s*)?"
_VERSION = r"\W{0,2}v?\d+(?:\.[\dx]+)+[\w.+-]*\W{0,2}"
_NUMBER = r"\s*(?:\(#\d+\))?\s*$"
_RELEASE = re.compile(
    rf"^chore\(release\)|{_PREFIX}(?:"
    # ``release the lock`` is not a release: a version has to follow, or nothing.
    rf"(?:(?:prepare|start|cut|tag|publish|bump|update)\s+)?(?:for\s+|the\s+|docs for\s+)*"
    rf"(?:new\s+)?(?:release|version|bump)?\s*(?:version|to|for|of|from {_VERSION} to)*\s*{_VERSION}"
    rf"(?:\s*(?:release|final|dev))?|"
    rf"bump(?:ing)?\s+(?:the\s+)?(?:dev\s+)?version(?:\s+number)?(?:\s+to\s+\S+)?|version bump|"
    rf"bump to dev version|(?:add\s+)?(?:a\s+)?new changelog(?: entry| section)?|"
    rf"update\s+(?:the\s+)?change(?:s|log)(?:\.\w+)?(?:\s+for\s+\S+(?:\s+release)?)?"
    rf"){_NUMBER}",
    re.IGNORECASE,
)
_BUMP = re.compile(
    rf"{_PREFIX}(?:bump|update|upgrade)s?\s+(?:"
    r"\S+(?:\s+requirement)?\s+from\s+\S+\s+to\s+\S+|the \S+ group\b|dependency\s+\S+\s+to\s|"
    r"pre-commit hooks?\b)|pre-commit autoupdate|\[pre-commit\.ci\]|lock file maintenance",
    re.IGNORECASE,
)
_DEPENDENCY_BOT = re.compile(
    r"dependabot|renovate|pre-commit-ci|pyup-bot|greenkeeper|snyk-bot|allcontributors",
    re.IGNORECASE,
)
_REVERT = re.compile(r"^(?:revert\b|reapply\b)", re.IGNORECASE)
_GITHUB_MERGE = re.compile(r"^Merge pull request #(\d+) from (\S+)")
_GITLAB_MERGE = re.compile(r"^See merge request \S*!(\d+)\s*$", re.MULTILINE)


@dataclass(frozen=True)
class _Commit:
    sha: str
    merge: bool
    date: str
    author: str
    message: str
    files: tuple[str, ...]


def collect_commits(
    root: Path,
    *,
    until: str | None = None,
    limit: int | None = None,
    min_words: int = 15,
    skipped: Counter[str] | None = None,
) -> list[SourceItem]:
    """Commits reachable from HEAD, or from the revision ``until``, that say something.

    A message under ``min_words`` words is left out whatever its diff holds, because only
    the message is read. A revert is always kept: what was undone is worth knowing.
    A merge commit counts only when it carries a pull request's description.
    """
    skipped = Counter() if skipped is None else skipped
    start = resolve(root, until)
    if start is None:
        skipped["commit:no_history"] += 1
        return []
    items: list[SourceItem] = []
    if limit is not None and limit <= 0:
        return items
    for commit in _log(root, start):
        item = _item(commit, min_words, skipped)
        if item is not None:
            items.append(item)
            if limit is not None and len(items) >= limit:
                break
    return items


def resolve(root: Path, revision: str | None) -> str | None:
    """The commit that ``revision`` names; ``None`` for a repository without commits."""
    name = f"{revision or 'HEAD'}^{{commit}}"
    try:
        out = git(root, "rev-parse", "--verify", "--quiet", "--end-of-options", name)
    except HistoryError as exc:
        if revision is not None:
            raise HistoryError(f"{revision!r} is not a commit of this repository") from exc
        return None
    # Older versions of Git echo the option.
    return out.decode().split()[-1]


def _log(root: Path, start: str) -> Iterator[_Commit]:
    """In batches, so that a limit does not wait for all of a long history."""
    shas = git(root, "rev-list", start, "--").split()
    for i in range(0, len(shas), _BATCH):
        yield from _read(root, b"\n".join(shas[i : i + _BATCH]) + b"\n")


def _read(root: Path, shas: bytes) -> Iterator[_Commit]:
    command = (
        # ``-m`` alone would show a merge once per parent; Git before 2.31 does that still.
        *("-c", "log.diffMerges=first-parent", "-c", "diff.relative=false"),
        *("log", "--stdin", "--no-walk=unsorted", "-z", "--no-color", "--encoding=UTF-8"),
        "--format=%x00%x01%H%x00%P%x00%cs%x00%an <%ae>%x00%B%x00",
    )
    # ``git`` puts its own options first, so these must come before the subcommand.
    try:
        out = git(root, *command, "-m", "--name-only", "--no-renames", "--no-ext-diff", stdin=shas)
    except HistoryError:
        # A clone made with --filter=tree:0 has messages but not the trees to compare.
        out = git(root, *command, "--no-patch", stdin=shas)
    fields = out.decode("utf-8", "replace").split("\0")
    starts = [i for i, field in enumerate(fields) if _SHA.fullmatch(field)]
    seen: set[str] = set()
    for i, end in zip(starts, [*starts[1:], len(fields)]):
        if end - i < _FIELDS - 1 or fields[i] in seen:
            continue
        seen.add(fields[i])
        sha, parents, date, author, message = fields[i : i + 5]
        files = (f.removeprefix("\n") for f in fields[i + 5 : end])
        yield _Commit(
            sha=sha[1:],
            merge=" " in parents,
            date=date,
            author=author,
            message=message,
            files=tuple(f for f in files if f)[:MAX_FILES],
        )


def _item(commit: _Commit, min_words: int, skipped: Counter[str]) -> SourceItem | None:
    message = tidy(commit.message).strip()
    ref, kind = f"commit:{commit.sha[:12]}", "commit"
    if commit.merge:
        pull = _merged_pull(message)
        if pull is None:
            skipped["commit:merge"] += 1
            return None
        number, branch, message = pull
        ref, kind = f"pull:{number}", "pull"
        if _DEPENDENCY_BOT.search(branch):
            skipped["commit:dependency_bump"] += 1
            return None
    dependency = "\nupdated-dependencies:" in message or _DEPENDENCY_BOT.search(commit.author)
    lines = [line for line in message.split("\n") if not _TRAILER.match(line)]
    text = without_markup("\n".join(lines))
    title = text.partition("\n")[0].strip()
    if dependency or (_BUMP.search(title) and count_words(text) < 3 * min_words):
        skipped["commit:dependency_bump"] += 1
        return None
    if _RELEASE.search(title):
        skipped["commit:release"] += 1
        return None
    if not text or (count_words(text) < min_words and not _REVERT.match(title)):
        skipped["commit:short"] += 1
        return None
    return make_item(
        ref, "pull" if kind == "pull" else "commit", commit.date, title, text, commit.files
    )


def _merged_pull(message: str) -> tuple[str, str, str] | None:
    """Number, branch and description of the pull request that a merge commit closes."""
    subject, _, body = message.partition("\n")
    github = _GITHUB_MERGE.match(subject)
    if github:
        return github[1], github[2], body.strip()
    gitlab = _GITLAB_MERGE.search(body)
    if gitlab:
        return gitlab[1], subject, _GITLAB_MERGE.sub("", body).strip()
    return None
