"""EmbeddingGemma 2, text only: pinned files, role prefixes and FastEmbed adapter.

FastEmbed 0.9.1 cannot load this export through ``add_custom_model``. Its tokenizer
config declares no usable length limit, and the graph requires image, video and
audio inputs that FastEmbed never sends.
"""

from __future__ import annotations

from collections.abc import Iterable
from functools import lru_cache
from pathlib import Path
from typing import Any

from memtomem.embedding.aliases import resolve_embedder_id
from memtomem.embedding.fastembed_cache import fastembed_offline
from memtomem.embedding.hub_telemetry import hub_telemetry_off

EMBEDDINGGEMMA2_MODEL = "onnx-community/embeddinggemma-2-ONNX"
EMBEDDINGGEMMA2_REVISION = "daa72c51243991dfcaf9f9137d2c573d8f7790c0"
EMBEDDINGGEMMA2_DIMENSION = 768
EMBEDDINGGEMMA2_MAX_TOKENS = 8192
EMBEDDINGGEMMA2_GRAPH = "onnx/model.onnx"
EMBEDDINGGEMMA2_WEIGHTS = "onnx/model.onnx_data"
# SHA-256 of each file the loader opens at this revision.
EMBEDDINGGEMMA2_SHA256 = {
    EMBEDDINGGEMMA2_GRAPH: "bc47de15f81208a5c99e5ab10f746d5e33b51ea228b7dc0bef9c133a94f1c1c3",
    EMBEDDINGGEMMA2_WEIGHTS: "9fd452bfc6916e5a92f080f8dada35598ca4512b21c65897d4c5974d5f9630a2",
    "config.json": "8d011bfe08b5e345bbe0b81e5c6fd02c381920b345b986047bc2a33ce7b90d1d",
    "tokenizer.json": "4d777ef5bdc1aa36227abdfb77c3e49e7b9c892d16e1b6bda41c393504828be4",  # gitleaks:allow
    "tokenizer_config.json": "17bd5d6e9364ca49a534e1502076593317c298d4a663623091ed45388f004874",  # gitleaks:allow
}

# The model's own retrieval prompts (``config_sentence_transformers.json``). They
# shape the vector space, so a change here must change ``embeddinggemma2_policy``.
QUERY_PREFIX = "task: search result | query: "
DOCUMENT_PREFIX = "title: none | text: "

_MODALITIES = ("image", "video", "audio")
_MODALITY_WIDTH = 512
_PAD = "<pad>"


def is_embeddinggemma2(model: str) -> bool:
    return resolve_embedder_id(model) == EMBEDDINGGEMMA2_MODEL


def embeddinggemma2_contract_error(model: str, dimension: int, variant: str) -> str | None:
    """Why an ONNX EmbeddingGemma 2 configuration cannot load, or ``None``.

    Shared by ``EmbeddingConfig``'s validator and the loader, because a field
    assigned after construction skips the validator.
    """
    if not is_embeddinggemma2(model):
        return None
    if dimension != EMBEDDINGGEMMA2_DIMENSION:
        return f"embeddinggemma-2 requires dimension={EMBEDDINGGEMMA2_DIMENSION}"
    if variant != "fp32":
        return "embeddinggemma-2 supports onnx_variant=fp32 only"
    return None


def embeddinggemma2_policy() -> str:
    """The part of the embedding policy fingerprint this model adds."""
    return (
        f":embeddinggemma2={EMBEDDINGGEMMA2_REVISION}"
        f":tokenizer={EMBEDDINGGEMMA2_SHA256['tokenizer.json']}"
        ":sentence-embedding:l2:retrieval-prompts:v1"
    )


def embeddinggemma2_snapshot(cache_dir: Path) -> Path:
    """The pinned snapshot, from the cache when it is complete, else downloaded."""
    from memtomem.embedding.hub_locks import prepare_hub_locks

    prepare_hub_locks(cache_dir)
    with hub_telemetry_off():
        try:
            return _verified_snapshot(cache_dir, local_files_only=True)
        except FileNotFoundError:
            # A Hub cache miss, or a file missing from a partial snapshot.
            if fastembed_offline():
                raise
        return _verified_snapshot(cache_dir, local_files_only=False)


def _verified_snapshot(cache_dir: Path, *, local_files_only: bool) -> Path:
    from huggingface_hub import snapshot_download

    from memtomem.embedding.profiles import _verify_file

    files = list(EMBEDDINGGEMMA2_SHA256)
    if not local_files_only:
        # Keep the model card and any licensing material with the weights.
        files.extend(("README.md", "LICENSE*", "NOTICE*"))
    snapshot = Path(
        snapshot_download(
            EMBEDDINGGEMMA2_MODEL,
            revision=EMBEDDINGGEMMA2_REVISION,
            cache_dir=str(cache_dir),
            allow_patterns=files,
            local_files_only=local_files_only,
        )
    )
    for name, expected in EMBEDDINGGEMMA2_SHA256.items():
        path = snapshot / name
        stat = path.stat()
        _verify_file(path, stat.st_mtime_ns, stat.st_size, expected)
    return snapshot


@lru_cache(maxsize=1)
def _text_embedding_class() -> Any:
    """Build the FastEmbed subclass on first load; FastEmbed is an optional extra."""
    import numpy as np
    from fastembed.common.model_description import (  # type: ignore[import-untyped]
        DenseModelDescription,
        ModelSource,
        PoolingType,
    )
    from fastembed.text.custom_text_embedding import (  # type: ignore[import-untyped]
        CustomTextEmbedding,
    )
    from tokenizers import Tokenizer

    class EmbeddingGemma2TextEmbedding(CustomTextEmbedding):  # type: ignore[misc]
        # Its own registries: the inherited ones are shared by every custom model.
        SUPPORTED_MODELS: list[Any] = []
        POSTPROCESSING_MAPPING: dict[str, Any] = {}

        def _load_tokenizer(self, model_dir: Path) -> None:
            tokenizer = Tokenizer.from_file(str(Path(model_dir) / "tokenizer.json"))
            tokenizer.enable_truncation(max_length=EMBEDDINGGEMMA2_MAX_TOKENS)
            tokenizer.enable_padding(pad_id=tokenizer.token_to_id(_PAD), pad_token=_PAD)
            self.tokenizer = tokenizer
            self.special_token_to_id = {
                token.content: token_id
                for token_id, token in tokenizer.get_added_tokens_decoder().items()
                if token.special
            }

        def _preprocess_onnx_input(self, onnx_input: dict[str, Any], **_: Any) -> dict[str, Any]:
            empty = np.zeros((0, _MODALITY_WIDTH), dtype=np.float32)
            return {**onnx_input, **{f"{name}_features": empty for name in _MODALITIES}}

    EmbeddingGemma2TextEmbedding.add_model(
        DenseModelDescription(
            model=EMBEDDINGGEMMA2_MODEL,
            sources=ModelSource(hf=EMBEDDINGGEMMA2_MODEL),
            dim=EMBEDDINGGEMMA2_DIMENSION,
            model_file=EMBEDDINGGEMMA2_GRAPH,
            # FastEmbed links external weights next to the graph only when listed.
            additional_files=[EMBEDDINGGEMMA2_WEIGHTS],
            description="EmbeddingGemma 2, text input",
            license="apache-2.0",
            size_in_GB=1.12,
        ),
        pooling=PoolingType.DISABLED,
        normalization=True,
        output_name="sentence_embedding",
    )
    return EmbeddingGemma2TextEmbedding


class EmbeddingGemma2:
    """Stands in for ``fastembed.TextEmbedding``, which keeps its model at ``.model``."""

    def __init__(self, snapshot: Path, cache_dir: Path, **options: Any) -> None:
        self.model = _text_embedding_class()(
            model_name=EMBEDDINGGEMMA2_MODEL,
            cache_dir=str(cache_dir),
            specific_model_path=str(snapshot),
            **options,
        )

    def embed(self, documents: list[str], batch_size: int = 256) -> Iterable[Any]:
        yield from self.model.embed(documents, batch_size=batch_size)
