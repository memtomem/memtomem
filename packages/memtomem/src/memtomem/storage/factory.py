"""Storage backend factory."""

from __future__ import annotations

from memtomem.config import (
    Mem2MemConfig,
    embedding_policy_fingerprint,
    rejected_embedding_files,
)
from memtomem.storage.sqlite_backend import SqliteBackend


def create_storage(
    config: Mem2MemConfig,
    *,
    bm25_path_fallback: bool = True,
    preserve_embedding_policy: bool = False,
) -> SqliteBackend:
    """Return the SQLite storage backend.

    ``bm25_path_fallback`` is passed to the backend unchanged; see
    ``create_components``.

    After a wizard reset was declined, rebuilding FTS must neither backfill
    missing vector policy rows nor adopt the new stamp on an empty store.
    """
    return SqliteBackend(
        config.storage,
        chunk_budget_config=config.indexing,
        dimension=config.embedding.dimension,
        embedding_provider=config.embedding.provider,
        embedding_model=config.embedding.model,
        embedding_policy_fingerprint=(
            "" if preserve_embedding_policy else embedding_policy_fingerprint(config.embedding)
        ),
        embedding_max_sequence_tokens=config.embedding.max_sequence_tokens,
        fts_tokenizer=config.search.tokenizer,
        bm25_path_fallback=bm25_path_fallback,
        rejected_embedding_config=rejected_embedding_files(config),
        # Ordinary builds only; recovery and probe opens construct their own
        # backend so they observe a dim=0 stamp instead of adopting it (#2416).
        adopt_unpopulated_embedding_stamp=not preserve_embedding_policy,
    )
