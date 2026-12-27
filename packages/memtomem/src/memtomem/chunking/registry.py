"""Chunker registry: routes files to the appropriate chunker by extension."""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path
from typing import TYPE_CHECKING

from memtomem.chunking.base import Chunker
from memtomem.chunking.code_languages import NEVER_INDEX_EXTENSIONS
from memtomem.chunking.generic_code import GenericCodeChunker
from memtomem.chunking.javascript import JavaScriptChunker
from memtomem.chunking.markdown import MarkdownChunker
from memtomem.chunking.python_code import PythonChunker
from memtomem.chunking.restructured_text import ReStructuredTextChunker
from memtomem.chunking.structured import StructuredChunker
from memtomem.chunking.treesitter_code import TreeSitterCodeChunker
from memtomem.models import Chunk

if TYPE_CHECKING:
    from memtomem.config import IndexingConfig


class ChunkerRegistry:
    """Maps file extensions to chunkers and dispatches ``chunk_file`` calls.

    All extension lookups are case-insensitive (normalized to lowercase).
    Extensions in :data:`NEVER_INDEX_EXTENSIONS` (``.lock``, ``.tmp``, ``.bak``)
    are never dispatched even if present in user configuration.

    When constructed with *fallback_chunker* and *config_provider*, any extra
    extension explicitly listed in ``config_provider().supported_extensions``
    (outside :data:`NEVER_INDEX_EXTENSIONS`) is included in
    :meth:`supported_extensions` and routed to *fallback_chunker*. Extensions
    neither statically registered nor explicitly configured return ``None``.
    """

    def __init__(
        self,
        chunkers: list[Chunker],
        *,
        fallback_chunker: Chunker | None = None,
        config_provider: Callable[[], IndexingConfig] | None = None,
    ) -> None:
        self._chunkers: list[Chunker] = list(chunkers)
        self._map: dict[str, Chunker] = {}
        for chunker in chunkers:
            for ext in chunker.supported_extensions():
                norm = ext.lower()
                if norm not in NEVER_INDEX_EXTENSIONS:
                    self._map[norm] = chunker
        self._fallback_chunker = fallback_chunker
        self._config_provider = config_provider

    @property
    def has_dynamic_fallback(self) -> bool:
        """True when this registry routes user opt-in extensions via a fallback chunker."""
        return self._fallback_chunker is not None

    def bind_config_provider(self, provider: Callable[[], IndexingConfig]) -> None:
        """Rebind the live ``IndexingConfig`` provider across registry and chunkers."""
        self._config_provider = provider
        seen: set[int] = set()
        candidates: list[object] = [*self._chunkers]
        if self._fallback_chunker is not None:
            candidates.append(self._fallback_chunker)
        for chunker in candidates:
            if id(chunker) in seen:
                continue
            seen.add(id(chunker))
            binder = getattr(chunker, "bind_config_provider", None)
            if callable(binder):
                binder(provider)

    def _dynamic_opt_in_extensions(self) -> frozenset[str]:
        if self._fallback_chunker is None or self._config_provider is None:
            return frozenset()
        cfg = self._config_provider()
        return frozenset(ext.lower() for ext in cfg.supported_extensions) - NEVER_INDEX_EXTENSIONS

    def get(self, extension: str) -> Chunker | None:
        norm = extension.lower()
        if norm in NEVER_INDEX_EXTENSIONS:
            return None
        chunker = self._map.get(norm)
        if chunker is not None:
            return chunker
        if self._fallback_chunker is not None and norm in self._dynamic_opt_in_extensions():
            return self._fallback_chunker
        return None

    def supported_extensions(self) -> frozenset[str]:
        return frozenset(self._map) | self._dynamic_opt_in_extensions()

    def chunk_file(self, file_path: Path, content: str) -> list[Chunk]:
        chunker = self.get(file_path.suffix)
        if chunker is None:
            return []
        return chunker.chunk_file(file_path, content)


def build_chunker_registry(
    indexing_config: IndexingConfig,
    *,
    config_provider: Callable[[], IndexingConfig] | None = None,
) -> ChunkerRegistry:
    """The one chunker set every indexing engine uses.

    The server's startup components and an ``IndexEngine`` built without a
    registry used to assemble this list separately and drifted apart (#2622):
    the engine's copy registered the code chunkers only under a hard chunk
    budget and built ``MarkdownChunker`` without the configured sizes. That
    copy is what the engine rebuilt by revert-to-stored and ``mm memory
    doctor`` ran, so without a hard budget they skipped code files the server
    indexes. (The budget audit builds one too, but always under a hard budget.)

    The code chunkers are registered unconditionally. Their tree-sitter
    imports happen at parse time, and a file that cannot be parsed falls back
    to block/line chunking, so a missing ``memtomem[code]`` extra changes how
    code is split, not whether it is indexed.
    """
    provider = config_provider if config_provider is not None else (lambda: indexing_config)
    generic_chunker = GenericCodeChunker(indexing_config=indexing_config, config_provider=provider)
    return ChunkerRegistry(
        [
            MarkdownChunker(indexing_config=indexing_config, config_provider=provider),
            StructuredChunker(indexing_config=indexing_config),
            ReStructuredTextChunker(),
            PythonChunker(
                indexing_config=indexing_config,
                config_provider=provider,
                fallback_chunker=generic_chunker,
            ),
            JavaScriptChunker(
                indexing_config=indexing_config,
                config_provider=provider,
                fallback_chunker=generic_chunker,
            ),
            TreeSitterCodeChunker(
                indexing_config=indexing_config,
                config_provider=provider,
                fallback_chunker=generic_chunker,
            ),
            generic_chunker,
        ],
        fallback_chunker=generic_chunker,
        config_provider=provider,
    )
