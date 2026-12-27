"""Embed new document text to compare it against stored passages (#2461).

Similarity probes — conflict neighbours, formation evidence, duplicate checks —
hold *document* text, so they must be embedded the way stored rows were. Two
existing calls get that wrong in opposite directions under an asymmetric model
like E5: ``embed_query`` uses the query role, and ``embed_texts`` uses the right
role but refuses over-budget input because it is the ingress path. A probe
vector is never stored, so truncating it is acceptable where it is not for a
stored one.
"""

from __future__ import annotations

import asyncio
import logging
from typing import TYPE_CHECKING

from memtomem.errors import ConfigError, EmbeddingError, Mem2MemError

if TYPE_CHECKING:
    from memtomem.config import Mem2MemConfig
    from memtomem.embedding.base import EmbeddingProvider

logger = logging.getLogger(__name__)


async def require_reembedding(config: Mem2MemConfig) -> None:
    """Raise ``ConfigError`` unless *config* can embed what a reset is about to delete.

    Call it right before the deletion, after any prompt. It takes the steps a new
    process takes (chunk profile, model files, runtime) and embeds one text, so no
    cause has to be listed here. ``memtomem-embed-small`` only: it loads from a
    directory the user keeps, and other models may need a download or a server.
    """
    from memtomem.chunking.bounded import validate_budget_configuration
    from memtomem.embedding.factory import create_embedder
    from memtomem.embedding.memtomem_small import ReportableError, selects_memtomem_small
    from memtomem.embedding.profiles import apply_e5_defaults

    if not selects_memtomem_small(config.embedding):
        return
    candidate = config.model_copy(deep=True)

    def check_settings() -> None:
        # In a worker thread: both resolve configured paths, which can be slow.
        apply_e5_defaults(candidate)
        validate_budget_configuration(candidate)

    embedder: EmbeddingProvider | None = None
    try:
        await asyncio.to_thread(check_settings)
        embedder = create_embedder(candidate.embedding)
        vector = await embed_document_probe(embedder, "memtomem")
        if len(vector) != candidate.embedding.dimension:
            raise ReportableError(f"it returned {len(vector)} values, not embedding.dimension")
    except Exception as exc:
        # Another error's text can hold a local path, so it goes to the log only.
        cause = exc.public_message if isinstance(exc, Mem2MemError) else None
        if isinstance(exc, ReportableError):
            cause = str(exc)
        if not cause:
            logger.warning("The embedding check before a reset failed: %s", exc)
            cause = (
                f"{type(exc.__cause__ or exc).__name__}. Check embedding.onnx_artifact_path and "
                "the indexing settings; the log has the details."
            )
        raise ConfigError(
            "Embedding reset refused; no vectors were deleted. The configured embedding.model "
            f"{config.embedding.model} cannot embed: {cause}"
        ) from exc
    finally:
        if embedder is not None:
            await embedder.close()


def _probe_capability(embedder: object):
    """Return the provider's ``embed_probe`` only when it genuinely defines one.

    ``Mock``/``AsyncMock`` fabricate any attribute on access, so a plain
    ``getattr`` would treat every test double as a probe-capable provider. Same
    rule as ``runtime.publish_onnx_batch_size``: a class method or an explicitly
    attached instance attribute counts.
    """
    class_method = getattr(type(embedder), "embed_probe", None)
    instance_dict = getattr(embedder, "__dict__", {})
    instance_method = instance_dict.get("embed_probe") if isinstance(instance_dict, dict) else None
    if not (callable(class_method) or callable(instance_method)):
        return None
    method = getattr(embedder, "embed_probe", None)
    return method if callable(method) else None


async def embed_document_probe(embedder: EmbeddingProvider, text: str) -> list[float]:
    """Embed ``text`` as a document for a similarity lookup that is never stored.

    Raises ``EmbeddingError`` on empty or whitespace-only input: a meaningless
    vector would still dense-search to *some* nearest row and present it as a
    neighbour.
    """
    if not text or not text.strip():
        raise EmbeddingError("Probe text cannot be empty")
    probe = _probe_capability(embedder)
    if probe is not None:
        return await probe(text)
    embeddings = await embedder.embed_texts([text])
    if not embeddings:
        raise EmbeddingError("No embeddings returned for probe")
    return embeddings[0]
