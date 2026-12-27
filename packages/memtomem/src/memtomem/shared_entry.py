"""What a write into an opted-in ``project_shared`` tier adds to its entry (ADR-0051).

A repository that keeps one file per write (``memory_scope.uses_entry_files``)
also has each entry name its author, as the tag ``author:<handle>``. Every
surface that can write there asks :func:`write_layout` before its privacy
guard, so the guard scans the tag with the rest of the entry. Everywhere else
the answer is the day file, and changes nothing.
"""

from __future__ import annotations

import asyncio
import logging
import os
import re
import shutil
import subprocess  # nosec B404
import time
import unicodedata
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from pathlib import Path
from typing import TYPE_CHECKING

from memtomem.chunking.markdown import _HEADING_RE, MarkdownChunker, leading_frontmatter
from memtomem.memory_scope import (
    NO_TEXT_REFUSAL,
    RETIRED_LINE_REFUSAL,
    MemoryScopeError,
    default_write_file_name,
    holds_retired_line,
    new_entry_token,
    resolve_entry_target,
    resolve_scope_target,
    uses_entry_files,
)

if TYPE_CHECKING:
    from memtomem.config import Mem2MemConfig
    from memtomem.models import Chunk, IndexingStats
    from memtomem.tools.memory_writer import WrittenSource

logger = logging.getLogger(__name__)

AUTHOR_TAG_PREFIX = "author:"
AUTHOR_MAX_CHARS = 64

NO_AUTHOR_NOTICE = (
    "The entry has no author tag: neither memory.author nor `git config user.name` gave a "
    "name. Set one to have later entries say who wrote them."
)

_GIT_TIMEOUT_S = 3.0
_GIT_NAME_TTL_S = 60.0
#: Project root -> when its ``user.name`` is asked for again, and the name.
_git_names: dict[Path, tuple[float, str]] = {}
# A caller inside a Git hook has the hook's repository in these; the question is
# about the project the entry is written to.
_GIT_REPOSITORY_VARIABLES = ("GIT_DIR", "GIT_WORK_TREE", "GIT_COMMON_DIR", "GIT_INDEX_FILE")
_EMAIL_RE = re.compile(r"<?[^\s@<>]+@[^\s@<>]+>?")


def bounded_handle(raw: str) -> str:
    """``raw`` as one line of at most :data:`AUTHOR_MAX_CHARS` characters, or ``""``.

    Control, format and surrogate characters and line separators are removed, and a comma
    becomes a space, because the tag filters split on commas.
    """
    kept = (
        " " if ch in ",\t" else ch
        for ch in raw
        if ch == "\t" or unicodedata.category(ch) not in ("Cc", "Cf", "Cs", "Zl", "Zp")
    )
    return " ".join("".join(kept).split())[:AUTHOR_MAX_CHARS].rstrip()


def _author_handle(raw: str) -> str:
    """:func:`bounded_handle`, or ``""`` for a name that holds an email address.

    An address must not reach a file the project commits, whichever setting it is in.
    """
    handle = bounded_handle(raw)
    # Both forms: removing a character can join an address, or cut one short.
    return "" if _EMAIL_RE.search(raw) or _EMAIL_RE.search(handle) else handle


def _git_user_name(project_root: Path) -> str:
    """``git config user.name`` in ``project_root``, or ``""``.

    Only that key is asked for, never ``user.email``.
    """
    git = shutil.which("git")
    if git is None:
        return ""
    env = {k: v for k, v in os.environ.items() if k not in _GIT_REPOSITORY_VARIABLES}
    try:
        result = subprocess.run(  # nosec B603
            [git, "-C", str(project_root), "config", "--get", "user.name"],
            env=env,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            timeout=_GIT_TIMEOUT_S,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        logger.warning("could not ask git for user.name", exc_info=True)
        return ""
    if result.returncode != 0:
        return ""
    return result.stdout.decode("utf-8", errors="replace").strip()


def _author_from_git(project_root: Path) -> str:
    """The bounded ``user.name`` of ``project_root``, asked of git at most once a minute.

    Many agents can save through one server, and a git process for each write
    would be the slowest part of it. Only a name is kept: a repository without
    one is asked again, so setting it takes effect on the next write.
    """
    now = time.monotonic()
    known = _git_names.get(project_root)
    if known is not None and now < known[0]:
        return known[1]
    name = _author_handle(_git_user_name(project_root))
    if name:
        _git_names[project_root] = (now + _GIT_NAME_TTL_S, name)
    return name


def author_tag_in(tags: Iterable[object] | None) -> str | None:
    """The first ``author:`` tag among ``tags``."""
    for tag in tags or ():
        if isinstance(tag, str) and tag.strip().casefold().startswith(AUTHOR_TAG_PREFIX):
            return tag
    return None


def entry_head(lines: list[str]) -> tuple[int, int, int]:
    """``(heading, header, end)``: where an entry file's heading and generated header are.

    ``heading`` is the row of its heading, or ``header`` without one. ``header`` to
    ``end`` is the blockquote header ``memory_writer`` generates: an exact creation
    line and the tags line below it, if any. It is empty without a creation line.
    Any other quoted line is text, also right below the header.
    """

    def past_blank(at: int) -> int:
        while at < len(lines) and not lines[at].strip():
            at += 1
        return at

    # Frontmatter someone added by hand has to stay the first thing in the file.
    frontmatter = leading_frontmatter("\n".join(lines))
    heading = at = past_blank(frontmatter.count("\n") if frontmatter else 0)
    if at < len(lines) and _HEADING_RE.match(lines[at]):
        at = past_blank(at + 1)
    end = at
    if at < len(lines) and CREATED_LINE_RE.fullmatch(lines[at]):
        end += 1
        if end < len(lines) and lines[end].startswith(TAGS_LINE):
            end += 1
    return heading, at, end


def stamp_entry_metadata(chunks: list[Chunk], text: str) -> None:
    """Give every chunk of an entry file the author and creation time of its header.

    The file is one entry (ADR-0051), so its header decides, over a header that is
    part of the memory's own text. The chunker instead ends its reach at the next
    heading of its level or above. The chunks of any other file stay as they are.
    """
    lines = text.split("\n")
    _, at, end = entry_head(lines)
    if at == end:
        return
    header = "\n".join(lines[at:end])
    author = author_tag_in(MarkdownChunker._extract_section_blockquote_tags(header)[0])
    created = MarkdownChunker._section_created_at(header)
    for chunk in chunks:
        own = {tag for tag in chunk.metadata.tags if author_tag_in([tag]) is None}
        tags = tuple(sorted(own if author is None else {*own, author}))
        chunk.metadata = replace(chunk.metadata, tags=tags, entry_created_at=created)


def certainly_absent(path: Path) -> bool:
    """Whether nothing is at ``path``, for certain."""
    try:
        path.lstat()
    except (FileNotFoundError, NotADirectoryError):
        return True
    except OSError:
        return False
    return False


def still_holds(written: WrittenSource, text: str) -> bool:
    """Whether the very file that was written holds ``text`` and nothing else now."""
    from memtomem.indexing.redaction_exemption import indexer_text
    from memtomem.tools.memory_writer import open_written

    try:
        with open_written(written) as handle:
            data = handle.read()
    except OSError:
        return False
    return indexer_text(data, errors="replace") == indexer_text(
        text.encode("utf-8", errors="replace"), errors="replace"
    )


async def entry_confirmed(storage, source: WrittenSource, text: str, stats: IndexingStats) -> bool:
    """Whether the new entry file holds what was written, and the index has chunks of it.

    The engine reports an embedding failure, an exclusion or a relink instead of
    raising, and counts a file that was emptied meanwhile as current.
    """
    return (
        not stats.errors
        and bool(stats.current_files)
        and await storage.count_chunks_by_source(source.source_path) > 0
        and await asyncio.to_thread(still_holds, source, text)
    )


def unconfirmed_entry(target: Path, stats: IndexingStats | None, cause: str = "") -> str:
    """What a save says when :func:`entry_confirmed` does not hold, or was not reached."""
    if stats is not None:
        cause = "; ".join(stats.errors) or "the file changed, or was not indexed"
    return (
        f"the entry was written to {target}, but it could not be confirmed as saved ({cause}). "
        "Do not send it again: look at the file, and run `mm index` on it if the entry is there."
    )


#: The header ``memory_writer.format_entry_block`` puts under an entry's heading.
#: An ``## `` line without it is part of the entry it is in.
TAGS_LINE = "> tags: "
CREATED_LINE_RE = re.compile(r"> created: \d{4}-\d{2}-\d{2}T[0-9:.+Z-]+")


def has_searchable_text(text: str) -> bool:
    """Whether a file with ``text`` has a chunk to find, as the indexer chunks it.

    A heading with nothing below it but the generated header has none. The
    creation line of an entry without tags would be a chunk, and says nothing.
    """
    rows = [row for row in text.split("\n") if not CREATED_LINE_RE.fullmatch(row)]
    chunks = MarkdownChunker().chunk_file(Path("entry.md"), "\n".join(rows))
    return any(chunk.content.strip() for chunk in chunks)


def entry_text_refusal(text: str) -> str | None:
    """Why ``text`` cannot be an entry file, or ``None``. Every save and edit asks this.

    A line break other than LF makes every chunk of a file read-only, so the
    memory could be saved and then neither edited nor deleted.
    """
    from memtomem.indexing.redaction_exemption import indexer_text
    from memtomem.tools.memory_writer import NonLfLineBreakError, require_lf_line_breaks

    try:
        # The index reads CR and CRLF as LF, so they are no obstacle.
        require_lf_line_breaks(
            indexer_text(text.encode("utf-8", errors="replace"), errors="replace")
        )
    except NonLfLineBreakError as exc:
        return (
            f"The text holds {', '.join(exc.separators)}, which the index does not count as a line "
            "break, so the shared memory could not be edited or deleted later; nothing was written. "
            "Replace it with an ordinary line break, or with an escape where it is part of a "
            "value, and retry."
        )
    if holds_retired_line(text):
        return RETIRED_LINE_REFUSAL
    return None if has_searchable_text(text) else NO_TEXT_REFUSAL


@dataclass(frozen=True, slots=True)
class WriteLayout:
    """Where one write goes and what it adds, decided once before its target is chosen.

    ``token=None`` is every write outside a tier that opted in: a day file, the
    caller's tags as given, nothing refused.
    """

    scope: str
    date_str: str
    #: The random part of the entry file's name, one per operation (#2005): the target
    #: is named again under the lock when the session's namespace changed.
    token: str | None = None
    #: ``author:<handle>``, or ``None`` when no name was found.
    author_tag: str | None = None
    #: The project whose marker decided it, for a tier of entry files.
    project_root: Path | None = None

    @property
    def entry_files(self) -> bool:
        return self.token is not None

    def target(
        self,
        base: Path,
        namespace: str | None,
        config: Mem2MemConfig,
        *,
        scope: str | None,
    ) -> Path:
        """The default target under ``base``, judged where it resolves (#2807).

        ``scope`` is ``resolve_scope_target``'s, for a day file.

        Raises:
            MemoryScopeError: The path leads out of the tier or, for an entry
                file, through any link.
        """
        name = default_write_file_name(
            namespace,
            config.namespace.default_namespace,
            date_str=self.date_str,
            token=self.token,
        )
        dirs = config.indexing.project_memory_dirs
        if self.entry_files:
            return resolve_entry_target(base, name, project_memory_dirs=dirs)
        return resolve_scope_target(base, name, scope=scope, project_memory_dirs=dirs)

    def recheck(self, target: Path, scope: str | None = None) -> None:
        """Refuse a write whose destination keeps the other layout than this one.

        Asked under the target's lock, of every destination: a ``git pull`` can
        bring the marker while a write waits, named file or not, and a day file
        can be a link into another tier. ``scope`` is the destination's, when it
        is not the one this was decided for.

        Raises:
            MemoryScopeError: The layouts differ, or the marker cannot be used.
        """
        if uses_entry_files(target, scope or self.scope) != self.entry_files:
            raise MemoryScopeError(
                "The repository this write lands in stores shared memory another way than the "
                "write was prepared for: its .memtomem/shared-memory.json changed meanwhile, or "
                "the file is a link into it. Nothing was written. Retry, without a named or "
                "linked file."
            )

    def tagged(self, tags: list[str] | None) -> list[str] | None:
        """``tags`` with the author, unless the caller named one or there is none to add."""
        if self.author_tag is None or author_tag_in(tags):
            return tags
        return [*(tags or []), self.author_tag]

    def refusal(self, content: str, title: str | None, tags: list[str] | None) -> str | None:
        """Why this entry cannot be written to an entry file, or ``None``.

        Judged on the block as it will be written: the writer strips the content,
        and a tag is quoted.
        """
        if not self.entry_files:
            return None
        from memtomem.tools.memory_writer import entry_block_view

        return entry_text_refusal(entry_block_view(content, title, tags))

    def notice(self, *tag_lists: Sequence[str] | None) -> str | None:
        """What the result says when an entry with one of ``tag_lists`` has no author."""
        if not self.entry_files or self.author_tag is not None:
            return None
        return None if all(map(author_tag_in, tag_lists)) else NO_AUTHOR_NOTICE


async def write_layout(
    path: Path | None,
    *,
    scope: str,
    config: Mem2MemConfig,
    named_file: str | None = None,
) -> WriteLayout:
    """The layout of a ``scope`` write at or below ``path``, a tier directory or a file in it.

    ``path=None`` is a caller that has no project; its own resolver says so.
    ``config`` is read for ``memory.author`` once the tier is known to have opted
    in. ``named_file`` is how the caller spells the argument that named the
    target, when one did: two writers naming one file is the conflict entry files
    remove, so it is refused.

    Raises:
        MemoryScopeError: The project's marker cannot be used, or ``named_file``
            was given for a tier that keeps one file per write.
    """
    date_str = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    if (
        path is None
        or scope != "project_shared"
        or not await asyncio.to_thread(uses_entry_files, path, scope)
    ):
        return WriteLayout(scope, date_str)
    if named_file is not None:
        raise MemoryScopeError(
            f"This repository keeps one file per shared memory (.memtomem/shared-memory.json), "
            f"so {named_file} cannot be used for a project_shared write; nothing was written. "
            f"Leave {named_file} out and the entry gets a file of its own."
        )
    # ``uses_entry_files`` found ``path`` under ``<root>/.memtomem/memories``.
    root = next(p for p in (path, *path.parents) if p.name == ".memtomem").parent
    handle = _author_handle(config.memory.author)
    if not handle:
        handle = await asyncio.to_thread(_author_from_git, root)
    return WriteLayout(
        scope,
        date_str,
        token=new_entry_token(),
        author_tag=f"{AUTHOR_TAG_PREFIX}{handle}" if handle else None,
        project_root=root,
    )
