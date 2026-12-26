"""Merged pull requests and closed issues, read through the person's own ``gh``."""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
from collections import Counter
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from memtomem.backfill.model import SourceItem
from memtomem.backfill.sources.commits import _BUMP, _DEPENDENCY_BOT, _RELEASE, resolve
from memtomem.backfill.sources.text import (
    ITEM_CHARS,
    MAX_FILES,
    cited_files,
    clip,
    count_words,
    make_item,
    mask_secrets,
    tidy,
    without_dumps,
    without_markup,
)
from memtomem.backfill.tree import HistoryError, git

_REMOTE = re.compile(
    r"^(?:https?://(?:[^@/]+@)?|ssh://git@|git://|git@)(?:www\.|ssh\.)?github\.com(?::\d+)?[/:]"
    r"([\w.-]+)/([\w.-]+?)(?:\.git)?/?$",
    re.IGNORECASE,
)
_MAINTAINERS = frozenset({"OWNER", "MEMBER", "COLLABORATOR"})
_PAGE = 50
_MAX_PAGES = 200
_TIMEOUT = 60
_MIN_WORDS = 15
_COMMENT_CHARS = 1_500

_COMMENTS = (
    "comments(last: 20) { nodes { authorAssociation body createdAt author { __typename } } }"
)
_COMMON = f"number title body closedAt authorAssociation author {{ login __typename }} {_COMMENTS}"
_QUERIES = {
    "pull": f"""query($owner: String!, $name: String!, $size: Int!, $after: String) {{
  repository(owner: $owner, name: $name) {{
    page: pullRequests(states: MERGED, first: $size, after: $after,
                       orderBy: {{field: CREATED_AT, direction: DESC}}) {{
      pageInfo {{ hasNextPage endCursor }}
      nodes {{ {_COMMON} mergedAt files(first: {MAX_FILES}) {{ nodes {{ path }} }}
        reviews(last: 10) {{ nodes {{ authorAssociation body createdAt author {{ __typename }}
          comments(first: 5) {{ nodes {{ path body }} }} }} }} }} }} }} }}""",
    "issue": f"""query($owner: String!, $name: String!, $size: Int!, $after: String) {{
  repository(owner: $owner, name: $name) {{
    page: issues(states: CLOSED, first: $size, after: $after,
                 orderBy: {{field: CREATED_AT, direction: DESC}}) {{
      pageInfo {{ hasNextPage endCursor }}
      nodes {{ {_COMMON} }} }} }} }}""",
}


class _Refused(Exception):
    """``gh`` could not answer."""


def collect_github(
    root: Path,
    *,
    limit: int,
    until: str | None = None,
    skipped: Counter[str] | None = None,
) -> list[SourceItem]:
    """The newest ``limit`` merged pull requests and closed issues, with maintainers' comments.

    Returns nothing, with the reason in ``skipped``, when GitHub is not where the project
    lives or ``gh`` is not ready. ``until`` leaves out what came after that commit.
    """
    skipped = Counter() if skipped is None else skipped
    if limit <= 0:
        return []
    repository = _repository(root)
    if repository is None:
        skipped["github:origin_is_not_github"] += 1
        return []
    gh = shutil.which("gh")
    if gh is None:
        skipped["github:gh_not_installed"] += 1
        return []
    if not _logged_in(gh):
        skipped["github:gh_not_logged_in"] += 1
        return []
    cutoff = _commit_time(root, until) if until else None
    items: list[SourceItem] = []
    for kind in ("pull", "issue"):
        try:
            _collect(gh, repository, kind, root, limit, cutoff, items, skipped)
        except _Refused:
            skipped[f"github:{kind}s_not_readable"] += 1
    items.sort(key=lambda i: i.date, reverse=True)
    return items[:limit]


def _repository(root: Path) -> tuple[str, str] | None:
    try:
        url = git(root, "remote", "get-url", "origin").decode("utf-8", "replace").strip()
    except HistoryError:
        return None
    match = _REMOTE.match(url)
    return (match[1], match[2]) if match else None


def _commit_time(root: Path, revision: str) -> str:
    sha = resolve(root, revision) or "HEAD"
    # In UTC and in GitHub's own form, so that the two compare as text.
    out = git(root, "show", "-s", "--format=%ct", sha).decode().split()[-1]
    return datetime.fromtimestamp(int(out), UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _run(gh: str, *args: str) -> subprocess.CompletedProcess[bytes]:
    env = {**os.environ, "GH_PROMPT_DISABLED": "1", "NO_COLOR": "1", "GH_NO_UPDATE_NOTIFIER": "1"}
    env.pop("GH_DEBUG", None)
    try:
        return subprocess.run(
            [gh, *args],
            check=False,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            env=env,
            timeout=_TIMEOUT,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise _Refused from exc


def _logged_in(gh: str) -> bool:
    # Unlike ``gh auth status`` this stays off the network. The token it prints is dropped.
    try:
        return _run(gh, "auth", "token", "--hostname", "github.com").returncode == 0
    except _Refused:
        return False


def _collect(
    gh: str,
    repository: tuple[str, str],
    kind: str,
    root: Path,
    limit: int,
    cutoff: str | None,
    items: list[SourceItem],
    skipped: Counter[str],
) -> None:
    after: str | None = None
    kept = 0
    for _ in range(_MAX_PAGES):
        page = _page(gh, repository, kind, min(_PAGE, limit), after)
        for node in _nodes(page):
            item = _item(node, kind, root, cutoff, skipped)
            if item is not None:
                items.append(item)
                kept += 1
        info = page.get("pageInfo") or {}
        after = info.get("endCursor")
        if kept >= limit or not info.get("hasNextPage") or not after:
            return


def _page(
    gh: str, repository: tuple[str, str], kind: str, size: int, after: str | None
) -> dict[str, Any]:
    owner, name = repository
    args = ["-f", f"query={_QUERIES[kind]}", "-f", f"owner={owner}", "-f", f"name={name}"]
    args += ["-F", f"size={size}"]
    if after:
        args += ["-f", f"after={after}"]
    done = _run(gh, "api", "graphql", "--hostname", "github.com", *args)
    if done.returncode != 0:
        raise _Refused
    try:
        page = json.loads(done.stdout)["data"]["repository"]["page"]
    except (ValueError, KeyError, TypeError) as exc:
        raise _Refused from exc
    if not isinstance(page, dict):
        raise _Refused
    return page


def _nodes(holder: Any) -> list[dict[str, Any]]:
    nodes = holder.get("nodes") if isinstance(holder, dict) else None
    return [n for n in nodes or () if isinstance(n, dict)]


def _item(
    node: dict[str, Any], kind: str, root: Path, cutoff: str | None, skipped: Counter[str]
) -> SourceItem | None:
    when = str(node.get("mergedAt") or node.get("closedAt") or "")
    number, title = node.get("number"), tidy(str(node.get("title") or "")).strip()
    if not isinstance(number, int) or not when:
        return None
    if cutoff and when > cutoff:
        return None
    login = str((node.get("author") or {}).get("login") or "")
    if _DEPENDENCY_BOT.search(login) or _BUMP.search(title) or _RELEASE.search(title):
        skipped["github:bump_or_release"] += 1
        return None
    body = _clean(node.get("body"))
    comments = _comments(node, cutoff)
    if kind == "issue" and not comments and node.get("authorAssociation") not in _MAINTAINERS:
        # Nobody who decides answered, so it holds a question and no decision.
        skipped["github:issue_without_maintainer"] += 1
        return None
    if count_words(" ".join([title, body, *comments])) < _MIN_WORDS:
        skipped["github:short"] += 1
        return None
    text = _fit(f"{title}\n\n{body}".strip(), comments)
    files = [str(f.get("path")) for f in _nodes(node.get("files")) if f.get("path")]
    return make_item(
        f"{kind}:{number}",
        "pull" if kind == "pull" else "issue",
        when[:10],
        title,
        text,
        files or cited_files(text, root),
    )


def _clean(value: Any) -> str:
    # Masked before anything is cut out of it; ``make_item`` masks the joined text again.
    return without_dumps(without_markup(mask_secrets(tidy(str(value or "")))[0]))


def _comments(node: dict[str, Any], cutoff: str | None) -> list[str]:
    """What maintainers wrote, oldest first."""
    found: list[tuple[str, str]] = []
    for comment in _nodes(node.get("comments")) + _nodes(node.get("reviews")):
        when = str(comment.get("createdAt") or "")
        human = (comment.get("author") or {}).get("__typename") != "Bot"
        if not human or comment.get("authorAssociation") not in _MAINTAINERS:
            continue
        if cutoff and when > cutoff:
            continue
        parts = [_clean(comment.get("body"))]
        for remark in _nodes(comment.get("comments")):
            said = _clean(remark.get("body"))
            if count_words(said) >= 5:
                parts.append(f"On {remark.get('path')}: {said}")
        text = "\n".join(p for p in parts if p)
        if count_words(text) >= 5:
            found.append((when, clip(text, _COMMENT_CHARS)))
    return [text for _, text in sorted(found)]


def _fit(body: str, comments: list[str]) -> str:
    """The start of the body and the last comments: a thread ends with the decision."""
    # Less than the limit, because masking can still lengthen the text a little.
    room = ITEM_CHARS - 200
    head = clip(body, max(room // 2, room - sum(len(c) + 25 for c in comments)))
    room -= len(head)
    last: list[str] = []
    for comment in reversed(comments):
        room -= len(comment) + 25
        if room < 0:
            break
        last.append(f"Maintainer comment: {comment}")
    return "\n\n".join([head, *reversed(last)])
