"""Generic code and opt-in plain-text chunker (zero extra dependencies)."""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path
from typing import TYPE_CHECKING

from memtomem.chunking.base import split_source_lines
from memtomem.chunking.code_languages import (
    ALL_CODE_EXTENSIONS,
    GENERIC_CODE_EXTENSIONS,
    language_for_extension,
)
from memtomem.models import Chunk, ChunkMetadata, ChunkType

if TYPE_CHECKING:
    from memtomem.config import IndexingConfig

_TOKEN_CHAR_RATIO = 3  # matches StructuredChunker's rough chars-per-token estimate


def _estimate_tokens(text: str) -> int:
    return max(1, len(text) // _TOKEN_CHAR_RATIO)


class GenericCodeChunker:
    """Block/line-aware chunker for Tier-2 code and user opt-in text extensions.

    Splits on blank-line boundaries while keeping chunks within
    ``max_chunk_tokens``, subdividing oversized blocks on line boundaries. Every
    non-blank source line is preserved with accurate 1-based line ranges.
    """

    def __init__(
        self,
        *,
        max_chunk_tokens: int = 512,
        indexing_config: IndexingConfig | None = None,
        config_provider: Callable[[], IndexingConfig] | None = None,
    ) -> None:
        self._explicit_max_tokens = max_chunk_tokens
        self._indexing_config = indexing_config
        self._config_provider = config_provider

    def bind_config_provider(self, provider: Callable[[], IndexingConfig]) -> None:
        """Bind a live ``IndexingConfig`` provider so section swaps take effect."""
        self._config_provider = provider

    @property
    def _max_tokens(self) -> int:
        cfg = (
            self._config_provider() if self._config_provider is not None else self._indexing_config
        )
        if cfg is not None:
            return max(1, int(getattr(cfg, "max_chunk_tokens", self._explicit_max_tokens)))
        return max(1, self._explicit_max_tokens)

    def supported_extensions(self) -> frozenset[str]:
        return GENERIC_CODE_EXTENSIONS

    def chunk_file(
        self,
        file_path: Path,
        content: str,
        *,
        language: str | None = None,
        chunk_type: ChunkType | None = None,
    ) -> list[Chunk]:
        if not content.strip():
            return []
        lines = split_source_lines(content)
        suffix = file_path.suffix.lower()
        resolved_lang = language if language is not None else language_for_extension(suffix)
        resolved_type = (
            chunk_type
            if chunk_type is not None
            else (ChunkType.CODE_BLOCK if suffix in ALL_CODE_EXTENSIONS else ChunkType.RAW_TEXT)
        )
        return self.chunk_line_range(
            file_path,
            lines,
            1,
            len(lines),
            language=resolved_lang,
            chunk_type=resolved_type,
        )

    def chunk_line_range(
        self,
        file_path: Path,
        lines: list[str],
        start_line: int,
        end_line: int,
        *,
        language: str,
        chunk_type: ChunkType,
        heading_hierarchy: tuple[str, ...] | None = None,
    ) -> list[Chunk]:
        """Chunk 1-based inclusive ``lines[start_line - 1 : end_line]`` losslessly."""
        if start_line > end_line or start_line < 1 or end_line > len(lines):
            return []

        # Partition the slice into contiguous non-blank blocks (1-based start, end).
        blocks: list[tuple[int, int]] = []
        block_start: int | None = None
        for line_no in range(start_line, end_line + 1):
            if lines[line_no - 1].strip():
                if block_start is None:
                    block_start = line_no
            elif block_start is not None:
                blocks.append((block_start, line_no - 1))
                block_start = None
        if block_start is not None:
            blocks.append((block_start, end_line))

        if not blocks:
            return []

        max_tokens = self._max_tokens
        max_chars = max_tokens * _TOKEN_CHAR_RATIO
        chunks: list[Chunk] = []

        resolved_hierarchy = (
            heading_hierarchy if heading_hierarchy is not None else (file_path.stem,)
        )

        def emit_range(s: int, e: int) -> None:
            text = "\n".join(lines[s - 1 : e])
            if not text.strip():
                return
            chunks.append(
                Chunk(
                    content=text,
                    metadata=ChunkMetadata(
                        source_file=file_path,
                        heading_hierarchy=resolved_hierarchy,
                        chunk_type=chunk_type,
                        start_line=s,
                        end_line=e,
                        language=language,
                    ),
                )
            )

        def emit_block_split(s: int, e: int) -> None:
            buf_start = s
            buf_chars = 0
            for line_no in range(s, e + 1):
                line_len = len(lines[line_no - 1]) + 1
                if buf_chars > 0 and buf_chars + line_len > max_chars:
                    emit_range(buf_start, line_no - 1)
                    buf_start = line_no
                    buf_chars = 0
                buf_chars += line_len
            emit_range(buf_start, e)

        group_start: int | None = None
        group_end: int | None = None
        for blk_start, blk_end in blocks:
            blk_text = "\n".join(lines[blk_start - 1 : blk_end])
            if _estimate_tokens(blk_text) > max_tokens:
                if group_start is not None and group_end is not None:
                    emit_range(group_start, group_end)
                    group_start = group_end = None
                emit_block_split(blk_start, blk_end)
                continue

            if group_start is None:
                group_start, group_end = blk_start, blk_end
                continue

            candidate_text = "\n".join(lines[group_start - 1 : blk_end])
            if _estimate_tokens(candidate_text) <= max_tokens:
                group_end = blk_end
            else:
                if group_end is not None:
                    emit_range(group_start, group_end)
                group_start, group_end = blk_start, blk_end

        if group_start is not None and group_end is not None:
            emit_range(group_start, group_end)

        return chunks
