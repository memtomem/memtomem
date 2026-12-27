"""Commit messages: read, cleaned of what only a tool wrote, and masked."""

from __future__ import annotations

import re
from collections.abc import Iterator, Sequence
from dataclasses import dataclass
from pathlib import Path

from memtomem.history.git import HistoryError, git
from memtomem.history.secrets import mask_secrets

_BATCH = 4_000
#: A message shorter than this says nothing that its diff does not.
_MIN_WORDS = 5
#: Enough of a message to find it by. All of it is read again when it is shown.
_INDEXED_CHARS = 6_000
_CUT = "\n[...]\n"

# ── What is left out ──────────────────────────────────────────────────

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
# Possessive, and few repeats below: a title made for it could otherwise take forever.
_VERSION = r"\W{0,2}v?\d+(?:\.[\dx]+)++[\w.+-]*+\W{0,2}"
_NUMBER = r"\s*(?:\(#\d+\))?\s*$"
_RELEASE = re.compile(
    rf"^chore\(release\)|{_PREFIX}(?:"
    # ``release the lock`` is not a release: a version has to follow, or nothing.
    rf"(?:(?:prepare|start|cut|tag|publish|bump|update)\s+)?(?:for\s+|the\s+|docs for\s+)*"
    rf"(?:new\s+)?(?:release|version|bump)?\s*"
    rf"(?:(?:version|to|for|of|from {_VERSION} to)\s*){{0,3}}{_VERSION}"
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

_ANSI = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]")
# Control characters, and the invisible ones that would split a token in two for a scan.
_INVISIBLE = re.compile(
    "[\x00-\x08\x0b\x0c\x0e-\x1f\x7f\u00ad\u200b-\u200f\u202a-\u202e\u2060-\u2069\ufeff]"
)
_CJK = re.compile(r"[\u3040-\u30ff\u3400-\u9fff]")
_COMMENT = re.compile(r"<!--.*?(?:-->|\Z)", re.DOTALL)
_IMAGE = re.compile(r"!\[[^\]\n]{0,300}\]\([^)\n]{0,2000}\)|<img\b[^>\n]{0,2000}>")
_BLANK_LINES = re.compile(r"\n[ \t]*\n(?:[ \t]*\n)+")


@dataclass(frozen=True)
class Commit:
    sha: str
    merge: bool
    date: str
    """``YYYY-MM-DD``."""
    author: str
    message: str

    @property
    def ref(self) -> str:
        return f"commit:{self.sha[:12]}"


def head_commit(root: Path) -> str | None:
    """The commit at HEAD; ``None`` for a repository without commits."""
    try:
        out = git(root, "rev-parse", "--verify", "--quiet", "--end-of-options", "HEAD^{commit}")
    except HistoryError:
        return None
    # Older versions of Git echo the option.
    return out.decode().split()[-1]


def read_commits(root: Path, shas: Sequence[str]) -> Iterator[Commit]:
    for at in range(0, len(shas), _BATCH):
        out = git(
            root, "log", "--stdin", "--no-walk=unsorted", "-z", "--no-patch", "--no-color",
            "--encoding=UTF-8", "--format=%H%x00%P%x00%cs%x00%an <%ae>%x00%B",
            stdin="".join(f"{sha}\n" for sha in shas[at : at + _BATCH]).encode(),
        )  # fmt: skip
        fields = out.decode("utf-8", "replace").split("\0")
        for i in range(0, len(fields) - 4, 5):
            sha, parents, date, author, message = fields[i : i + 5]
            yield Commit(sha, " " in parents, date, author, message)


def cleaned(commit: Commit) -> tuple[str, str]:
    """Title and body to show: no trailers or template markup, secrets masked."""
    message = _tidy(commit.message).strip()
    if commit.merge and (pull := _merged_pull(message)):
        message = pull[2] or message
    title, _, body = mask_secrets(_without_markup(message))[0].strip().partition("\n")
    return " ".join(title.split()), body.strip()


def searchable(commit: Commit) -> tuple[str, str, str] | None:
    """Reference, title and body to index, or ``None`` for a commit that explains nothing.

    Those are merges without a pull request's description, releases, dependency bumps, and
    messages of a few words. A revert is always kept: what was undone is worth knowing.
    """
    message = _tidy(commit.message).strip()
    ref, branch = commit.ref, ""
    if commit.merge:
        pull = _merged_pull(message)
        if pull is None:
            return None
        number, branch, message = pull
        ref = f"pull:{number}"
    if "\nupdated-dependencies:" in message or _DEPENDENCY_BOT.search(f"{branch} {commit.author}"):
        return None
    text = _without_markup(message)
    # One space each: the rules below are slow on a long run of them.
    title = " ".join(text.partition("\n")[0].split())
    words = _count_words(text)
    if _RELEASE.search(title) or (_BUMP.search(title) and words < 3 * _MIN_WORDS):
        return None
    if words < _MIN_WORDS and not _REVERT.match(title):
        return None
    # Masked before it is cut: half a secret no longer looks like one.
    masked = mask_secrets(text)[0].strip()
    if len(masked) > _INDEXED_CHARS:
        # A long message says what matters at its start and its end.
        head = _INDEXED_CHARS * 2 // 3
        tail = _INDEXED_CHARS - head - len(_CUT)
        masked = f"{masked[:head].rstrip()}{_CUT}{masked[-tail:].lstrip()}"
    title, _, body = masked.partition("\n")
    return ref, title, body


def _tidy(text: str) -> str:
    """Text that is safe to scan, print and encode."""
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    text = _INVISIBLE.sub("", _ANSI.sub("", text))
    return text.encode("utf-8", "replace").decode("utf-8")


def _without_markup(message: str) -> str:
    lines = [line for line in message.split("\n") if not _TRAILER.match(line)]
    text = _IMAGE.sub("", _COMMENT.sub("", "\n".join(lines)))
    lines = [line for line in text.split("\n") if not re.match(r"\s*[-*] \[ \] ", line)]
    return _BLANK_LINES.sub("\n\n", "\n".join(lines)).strip()


def _count_words(text: str) -> int:
    # Chinese and Japanese have no spaces; two characters make about one word.
    return len(text.split()) + len(_CJK.findall(text)) // 2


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
