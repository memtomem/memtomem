"""Interpret recorded embedding identities without guessing missing fields."""

from __future__ import annotations

import logging
from collections.abc import Mapping
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from memtomem.embedding.aliases import resolve_embedder_id

if TYPE_CHECKING:
    from memtomem.config import EmbeddingConfig

logger = logging.getLogger(__name__)


def _is_onnx(provider: str | None) -> bool:
    return (provider or "").strip().lower() == "onnx"


def canonical_embedding_model(provider: str | None, model: str | None) -> str:
    """Spell an ONNX model as the fastembed id it loads (#2463).

    ONNX short aliases (``multilingual-e5-small``, ``bge-m3``) load the same
    model as their full ids, so both spellings name one identity. Other
    providers send the name to their API verbatim, where a short and a full
    name can be different models, so their spelling is kept as written.
    """
    model = model or ""
    return resolve_embedder_id(model) if _is_onnx(provider) else model


def same_embedding_model(
    provider_a: str | None, model_a: str | None, provider_b: str | None, model_b: str | None
) -> bool:
    """Whether two recorded models are one identity, ignoring ONNX alias spelling.

    Alias equivalence applies only when both sides are ONNX; any other pair
    compares the spelling exactly, as before.
    """
    if (model_a or "") == (model_b or ""):
        return True
    return (
        _is_onnx(provider_a)
        and _is_onnx(provider_b)
        and canonical_embedding_model(provider_a, model_a)
        == canonical_embedding_model(provider_b, model_b)
    )


def embedding_identity_complete(provider: str | None, model: str | None) -> bool:
    """A real provider needs a model; ``none`` deliberately needs none."""
    has_provider = bool((provider or "").strip())
    is_none = (provider or "").lower() == "none"
    has_model = bool((model or "").strip())
    return has_provider and (is_none or has_model)


def missing_identity_setting(provider: str | None, model: str | None) -> str | None:
    """The config key an incomplete identity lacks, or ``None`` when it is complete."""
    if embedding_identity_complete(provider, model):
        return None
    return "embedding.model" if (provider or "").strip() else "embedding.provider"


def identity_config_fix(provider: str | None, model: str | None) -> str | None:
    """What to fix first when a reset to this configured identity would be refused.

    ``None`` when the identity is complete. ``apply-current`` rejects a real
    provider with no model (#4335), so advice about a mismatch must not
    recommend it there (#4354).
    """
    key = missing_identity_setting(provider, model)
    if key is None:
        return None
    return f"set {key} in your configuration, then restart any running MCP server and `mm web`"


#: What to do when the store's embedding stamp is no longer the one this process
#: read (``changed_while_open``). A clause, so each caller keeps its own frame
#: ("To fix it, …."). It names no reset command: this process still holds the
#: settings it started with, and applying them would drop every vector built
#: under the stamp the store has now (#4444). It does not say who changed the
#: stamp either; the check only establishes that it differs.
STALE_PROCESS_FIX = (
    "restart this process after checking its configuration against the stored embedding "
    "settings, which changed while it was running; a reset from this process could delete "
    "existing vectors"
)


def embedding_mismatch_config_fix(
    mismatch: Mapping[str, Any], *, config: object | None = None
) -> str | None:
    """What to do instead of a reset, or ``None`` when a reset is the remedy.

    For a storage backend's ``embedding_mismatch``: :data:`STALE_PROCESS_FIX`
    when the stamp changed while this process was running, else any unusable
    embedding config section on *config*, else :func:`identity_config_fix` for
    the configured identity.
    """
    if mismatch.get("changed_while_open"):
        return STALE_PROCESS_FIX
    if config is not None:
        from memtomem.config import rejected_embedding_sections

        rejected = rejected_embedding_sections(config)
        if rejected:
            return (
                f"fix the rejected embedding configuration ({'; '.join(rejected)}), "
                "then restart any running MCP server and `mm web`"
            )
    configured = mismatch["configured"]
    return identity_config_fix(configured.get("provider"), configured.get("model"))


def model_mismatch_for_stamp(
    stored_provider: str | None,
    stored_model: str | None,
    configured_provider: str,
    configured_model: str,
) -> tuple[str, str, str, str] | None:
    """Compare stored and configured provider/model using open-time rules (#2422, #2463).

    Neither row present is unknown (no mismatch). Once either row exists, a
    partial identity is a mismatch even when its recorded half matches config,
    and a configured identity compares provider verbatim and model via
    :func:`same_embedding_model` whenever both configured fields are non-empty
    or the configured provider is a real provider missing its model.
    """
    if stored_provider is None and stored_model is None:
        return None
    incomplete = not embedding_identity_complete(stored_provider, stored_model)
    norm_stored_provider = stored_provider or ""
    norm_stored_model = stored_model or ""
    real_provider = bool(
        (configured_provider or "").strip()
        and (configured_provider or "").strip().lower() != "none"
    )
    if incomplete or (
        configured_provider
        and (configured_model or real_provider)
        and (
            norm_stored_provider != configured_provider
            or not same_embedding_model(
                norm_stored_provider, norm_stored_model, configured_provider, configured_model
            )
        )
    ):
        return (
            norm_stored_provider,
            norm_stored_model,
            configured_provider,
            configured_model,
        )
    return None


def require_complete_embedding_identity(provider: str | None, model: str | None) -> None:
    """Refuse recovery to an identity whose missing half cannot be inferred."""
    if not embedding_identity_complete(provider, model):
        missing = ", ".join(
            name
            for name, value in (("provider", provider), ("model", model))
            if not (value or "").strip()
        )
        raise ValueError(
            f"Cannot revert to stored embedding settings: {missing} is unknown. "
            "Restore the recorded identity from a known-good backup, or run "
            "'mm embedding-reset --mode apply-current' (CLI) / "
            'mem_embedding_reset(mode="apply_current") (MCP) to reset the DB '
            "(deletes all vectors), then run 'mm index --force <memory_dir>' to re-index."
        )


def embedding_identity_label(provider: str | None, model: str | None) -> str:
    """Display an unknown field explicitly, preserving ``none``'s empty model."""
    shown_provider = provider if (provider or "").strip() else "unknown"
    shown_model = model if (model or "").strip() else None
    model_label = shown_model or ("" if (provider or "").lower() == "none" else "unknown")
    return f"{shown_provider}/{model_label}"


@dataclass(frozen=True)
class EmbeddingIdentity:
    """The embedding settings a store records, read from a config at one moment.

    A value, not a view: the config it came from can be edited in place or
    replaced afterwards without changing it.
    """

    provider: str
    model: str
    dimension: int
    policy_fingerprint: str

    @property
    def artifact_digest(self) -> str | None:
        """The quantized artifact's manifest hash, or None when the policy names none.

        ``embedding_policy_fingerprint`` ends a quantized policy with
        ``:{variant}:{manifest sha256}``.
        """
        from memtomem.embedding.profiles import CPU_VARIANTS

        parts = self.policy_fingerprint.split(":")
        quantized = parts[0] == "onnx" and len(parts) >= 2 and parts[-2] in CPU_VARIANTS[1:]
        return parts[-1] if quantized else None

    @classmethod
    def from_config(cls, config: EmbeddingConfig) -> EmbeddingIdentity:
        """Raises ``ValueError`` when a quantized artifact's manifest is unreadable."""
        from memtomem.config import embedding_policy_fingerprint

        return cls(
            provider=config.provider,
            model=config.model,
            dimension=config.dimension,
            policy_fingerprint=embedding_policy_fingerprint(config),
        )

    def same_model_as(self, other: EmbeddingIdentity) -> bool:
        """Whether both name one model at one dimension, whatever their policies.

        The provider's case is ignored, as ``create_embedder`` ignores it. Two
        ``none`` identities always match: neither embeds anything, and a store
        reset to ``none`` keeps the previous model's name, which ``mm web``
        copies into its config at startup.
        """
        provider = self.provider.lower()
        if provider != other.provider.lower():
            return False
        if provider == "none":
            return True
        return (
            same_embedding_model(self.provider, self.model, other.provider, other.model)
            and self.dimension == other.dimension
        )

    def same_vectors_as(self, other: EmbeddingIdentity) -> bool:
        """Whether both identities embed into one vector space."""
        return self.same_model_as(other) and self.policy_fingerprint == other.policy_fingerprint

    def __str__(self) -> str:
        if self.provider.lower() == "none":
            # Its model may be a leftover name (see ``same_model_as``).
            return "none (BM25-only)"
        return f"{embedding_identity_label(self.provider, self.model)} ({self.dimension}d)"


def bind_embedding_identity(embedder: object, identity: EmbeddingIdentity) -> None:
    """Record on *embedder* the identity its vectors are made under.

    On the embedder rather than read from the storage backend at search time:
    ``revert_to_stored`` rewrites the backend's fields in place while a search
    may still await the embedder they used to describe (#4439).
    """
    setattr(embedder, "embedding_identity", identity)


def embedder_identity(embedder: object) -> EmbeddingIdentity | None:
    """The identity bound to *embedder*, or None when it carries none.

    An embedder not built by ``create_embedder`` has none, and a ``Mock``
    fabricates the attribute, so only a real identity counts.
    """
    identity = getattr(embedder, "embedding_identity", None)
    return identity if isinstance(identity, EmbeddingIdentity) else None


async def embedding_reset_counts(storage: object) -> tuple[int | None, int | None]:
    """``(chunks, vectors)`` for the reset-cost wording; ``None`` where unreadable.

    The vector count comes from ``read_embedding_stamp_fresh``, which reads the
    file, not from ``get_vector_count``: that one answers from a table flag set
    when this backend opened, so in a long-running server it misses a
    ``chunks_vec`` another process created and filled since (#2423 review).
    A storage without the fresh read reports the vector count as unknown.

    A failed count is reported as unknown rather than raised: the counts only
    shape the text around a reset, never whether it runs.
    """
    chunks: int | None = None
    try:
        chunks = int((await storage.get_stats())["total_chunks"])  # type: ignore[attr-defined]
    except Exception:
        logger.debug("chunk count for the reset wording failed", exc_info=True)
    return chunks, await embedding_vector_count(storage)


async def embedding_vector_count(storage: object) -> int | None:
    """Count all vector rows on disk, including orphans, or return None if unknown."""
    if hasattr(storage, "read_embedding_stamp_fresh"):
        try:
            return int((await storage.read_embedding_stamp_fresh())["vectors"])
        except Exception:
            logger.debug("vector count for the reset wording failed", exc_info=True)
    return None


def store_has_nothing_to_reset(chunks: int | None, vectors: int | None) -> bool:
    """Whether an embedding reset of this store would delete nothing.

    Both counts must be known and zero. ``vectors`` is the raw ``chunks_vec``
    row count, which can be non-zero with no chunks (orphan vectors), so the
    two are checked separately. An unknown count is not treated as empty.
    """
    return chunks == 0 and vectors == 0


def embedding_reset_cost(chunks: int, vectors: int | None) -> str:
    """One sentence saying what ``apply-current`` drops and what it leaves to re-index.

    ``vectors`` is the raw ``chunks_vec`` row count (``None`` when it could not
    be read): what ``reset_embedding_meta`` drops, orphans included (#2424).
    """
    dropped = "all vector rows" if vectors is None else f"{vectors} vector row(s)"
    if chunks == 0:
        reindex = "no chunks to re-index."
    else:
        reindex = f"{chunks} chunk(s) stay but need `mm index --force <path>` to re-embed."
    return f"Reset drops {dropped}; {reindex}"
