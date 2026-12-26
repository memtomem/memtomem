"""Trimming shared by the collectors, and the one way to make an item."""

from __future__ import annotations

import re
from collections.abc import Iterable
from pathlib import Path

from memtomem.backfill.model import SourceItem, SourceKind
from memtomem.backfill.sources.secrets import mask_secrets
from memtomem.tools.code_refs import extract_citations

ITEM_CHARS = 6_000
MAX_FILES = 40
_CUT = "\n[...]\n"

# ── Text ──────────────────────────────────────────────────────────────

_ANSI = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]")
# Control characters, and the invisible ones that would split a token in two for a scan.
_INVISIBLE = re.compile(
    "[\x00-\x08\x0b\x0c\x0e-\x1f\x7f\u00ad\u200b-\u200f\u202a-\u202e\u2060-\u2069\ufeff]"
)
_CJK = re.compile(r"[\u3040-\u30ff\u3400-\u9fff]")
_COMMENT = re.compile(r"<!--.*?(?:-->|\Z)", re.DOTALL)
_IMAGE = re.compile(r"!\[[^\]\n]{0,300}\]\([^)\n]{0,2000}\)|<img\b[^>\n]{0,2000}>")
_BLANK_LINES = re.compile(r"\n[ \t]*\n(?:[ \t]*\n)+")
_FENCE = re.compile(r"^[ \t]*(```+|~~~+)")
_NUMBERED = re.compile(r"^\s*\d+\s*[\t→|]")
MAX_CODE_LINES = 15
MAX_BLOCK_LINES = 40
MAX_LINE_CHARS = 2_000


def tidy(text: str) -> str:
    """Text that is safe to scan, print and encode."""
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    text = _INVISIBLE.sub("", _ANSI.sub("", text))
    return text.encode("utf-8", "replace").decode("utf-8")


def count_words(text: str) -> int:
    # Chinese and Japanese have no spaces; two characters make about one word.
    return len(text.split()) + len(_CJK.findall(text)) // 2


def clip(text: str, limit: int = ITEM_CHARS) -> str:
    if len(text) <= limit:
        return text
    head = limit * 2 // 3
    return f"{text[:head].rstrip()}{_CUT}{text[-(limit - head - len(_CUT)) :].lstrip()}"


def without_markup(text: str) -> str:
    """Markdown without what a template or a screenshot adds."""
    text = _IMAGE.sub("", _COMMENT.sub("", text))
    lines = [line for line in text.split("\n") if not re.match(r"\s*[-*] \[ \] ", line)]
    return _BLANK_LINES.sub("\n\n", "\n".join(lines)).strip()


def without_dumps(text: str) -> str:
    """Text without pasted files and logs: long code blocks and long unbroken runs of lines."""
    out: list[str] = []
    block: list[str] = []
    fence = ""

    def close(most: int, keep: int) -> None:
        if len(block) > most:
            out.extend([*block[:keep], f"[{len(block) - keep} pasted lines removed]"])
        else:
            out.extend(block)
        block.clear()

    for line in text.split("\n"):
        if len(line) > MAX_LINE_CHARS:
            line = clip(line, MAX_LINE_CHARS).replace("\n", " ")
        mark = _FENCE.match(line)
        if fence:
            if mark and mark[1].startswith(fence):
                close(MAX_CODE_LINES, 0)
                fence = ""
            else:
                block.append(line)
        elif mark:
            close(MAX_BLOCK_LINES, 3)
            fence = mark[1]
        elif not line.strip():
            close(MAX_BLOCK_LINES, 3)
            out.append("")
        elif not _NUMBERED.match(line):
            block.append(line)
    close(MAX_CODE_LINES if fence else MAX_BLOCK_LINES, 0 if fence else 3)
    return _BLANK_LINES.sub("\n\n", "\n".join(out)).strip()


def cited_files(text: str, top: Path) -> tuple[str, ...]:
    """The files of this repository that ``text`` names."""
    found: dict[str, None] = {}
    for citation in extract_citations(text):
        path = citation.path
        if path.startswith("/"):
            try:
                path = Path(path).relative_to(top).as_posix()
            except ValueError:
                continue
        try:
            if path not in found and (top / path).is_file():
                found[path] = None
        except (OSError, ValueError):
            continue
        if len(found) == MAX_FILES:
            break
    return tuple(found)


def make_item(
    ref: str, kind: SourceKind, date: str, title: str, text: str, files: Iterable[str] = ()
) -> SourceItem:
    """The only way to an item, so none leaves unmasked. Masks before it cuts: half a
    secret no longer looks like one."""
    title = " ".join(mask_secrets(tidy(title))[0].split())
    paths = tuple(dict.fromkeys(files))[:MAX_FILES]
    if paths and mask_secrets("\n".join(paths))[1]:
        paths = tuple(p for p in paths if not mask_secrets(p)[1])
    return SourceItem(
        ref=ref,
        kind=kind,
        date=date,
        title=clip(title, 200).replace("\n", " "),
        text=clip(mask_secrets(tidy(text))[0].strip()),
        files=paths,
    )
