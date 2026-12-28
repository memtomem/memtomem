"""memtomem's own small multilingual model: its pins, where it loads from, and its adapter.

Everything a new set of weights changes is in the block below. The export ships only
``model.onnx`` and ``tokenizer.json``, so FastEmbed's own loader, which needs a
``tokenizer_config.json``, cannot open it.
"""

from __future__ import annotations

from collections.abc import Iterable
from functools import lru_cache
from pathlib import Path
from typing import TYPE_CHECKING, Any

from memtomem._file_access import expand_setting_path

if TYPE_CHECKING:
    from memtomem.config import EmbeddingConfig

MEMTOMEM_SMALL_MODEL = "memtomem-embed-small"
# Where the files are published. The revision is a commit id.
MEMTOMEM_SMALL_HUB_REPO = "memtomem/memtomem-embed-small"
MEMTOMEM_SMALL_HUB_REVISION = "615f8c10c62e232cb34d4236108ddc0adc01c742"
# SHA-256 of both files. They are part of the embedding policy, so new weights never
# share an index with vectors of the old ones.
MEMTOMEM_SMALL_SHA256 = {
    "model.onnx": "ca033462b8286f5eb49ee32b2f35bb2a43df848a4644162df7b502977dce1511",
    "tokenizer.json": "9fb762c62954d937fcdaf57b659ba188c7a8a55073b91792f42b82d2821e5cbe",  # gitleaks:allow
}
# The graph uses 8-bit ``MatMulNBits``. Measured on arm64: 1.21 and older cannot open
# it, and 1.22 opens it but fails on the first run. FastEmbed allows both.
MEMTOMEM_SMALL_MIN_ORT = (1, 23)

MEMTOMEM_SMALL_DIMENSION = 384
MEMTOMEM_SMALL_MAX_TOKENS = 512
# The role prefixes and pooling shape the vector space too: a change here must change
# ``memtomem_small_policy``.
QUERY_PREFIX = "query: "
DOCUMENT_PREFIX = "passage: "
# How ``indexing.chunk_tokenizer_path`` names the published tokenizer.
MEMTOMEM_SMALL_TOKENIZER = f"model:{MEMTOMEM_SMALL_MODEL}"

_PAD = "<pad>"


def is_memtomem_small(model: str) -> bool:
    return model.lower() == MEMTOMEM_SMALL_MODEL


def memtomem_small_contract_error(
    model: str, dimension: int, max_sequence_tokens: int, variant: str
) -> str | None:
    """Why an ONNX configuration of this model cannot load, or ``None``.

    Shared by ``EmbeddingConfig``'s validator and the loader, because a field
    assigned after construction skips the validator.
    """
    if not is_memtomem_small(model):
        return None
    if dimension != MEMTOMEM_SMALL_DIMENSION:
        return f"{MEMTOMEM_SMALL_MODEL} requires dimension={MEMTOMEM_SMALL_DIMENSION}"
    if max_sequence_tokens != MEMTOMEM_SMALL_MAX_TOKENS:
        return f"{MEMTOMEM_SMALL_MODEL} requires max_sequence_tokens={MEMTOMEM_SMALL_MAX_TOKENS}"
    if variant != "fp32":
        return (
            f"{MEMTOMEM_SMALL_MODEL} has one set of weights, already quantized; "
            "leave onnx_variant at its default"
        )
    return None


def memtomem_small_policy() -> str:
    """The part of the embedding policy fingerprint this model adds."""
    return (
        f":{MEMTOMEM_SMALL_MODEL}={MEMTOMEM_SMALL_SHA256['model.onnx']}"
        f":tokenizer={MEMTOMEM_SMALL_SHA256['tokenizer.json']}"
        ":mean:l2:query-passage:v1"
    )


def loads_from_directory(model: str, artifact_path: str) -> bool:
    """Whether this model's files come from a local directory, never from a download."""
    return is_memtomem_small(model) and bool(artifact_path)


def check_local_files(embedding: EmbeddingConfig) -> None:
    """Raise ``ValueError`` when the directory *embedding* loads from is unusable.

    Called at startup and before ``mm init`` saves. Never downloads, and does nothing for another
    model. The checksums are cached by size and mtime, so a repeat costs two ``stat``.
    """
    if embedding.provider.lower() == "onnx" and loads_from_directory(
        embedding.model, embedding.onnx_artifact_path
    ):
        memtomem_small_snapshot(embedding.onnx_artifact_path)


def memtomem_small_snapshot(artifact_path: str) -> Path:
    """The directory holding both files, each checked against its pin.

    Without *artifact_path* it is the published revision, downloaded when not cached.
    Raises ``ValueError`` with a message that holds no local path.
    """
    from memtomem.embedding.fastembed_cache import resolve_fastembed_cache_dir
    from memtomem.embedding.profiles import (
        ChecksumMismatchError,
        pinned_snapshot,
        verify_pinned_files,
    )
    from memtomem.errors import ConfigError

    if not artifact_path:
        try:
            return pinned_snapshot(
                MEMTOMEM_SMALL_HUB_REPO,
                MEMTOMEM_SMALL_HUB_REVISION,
                MEMTOMEM_SMALL_SHA256,
                resolve_fastembed_cache_dir(),
            )
        except (ConfigError, ChecksumMismatchError):
            raise
        except Exception as exc:
            # Any other text comes from the Hub client, the network or the file system,
            # and can name the cache directory or a proxy.
            raise ValueError(
                f"{MEMTOMEM_SMALL_MODEL} could not be loaded from Hugging Face or the model "
                f"cache ({type(exc).__name__}). Check the network, HF_HUB_OFFLINE and the free "
                "disk space, or set embedding.onnx_artifact_path to a local directory that "
                "holds its model.onnx and tokenizer.json."
            ) from exc
    try:
        root = expand_setting_path("embedding.onnx_artifact_path", artifact_path).resolve()
        verify_pinned_files(root, MEMTOMEM_SMALL_SHA256)
    except FileNotFoundError as exc:
        raise ValueError(
            f"embedding.onnx_artifact_path has no {Path(exc.filename).name}; "
            f"{MEMTOMEM_SMALL_MODEL} needs both model.onnx and tokenizer.json there."
        ) from exc
    except (OSError, RuntimeError) as exc:
        raise ValueError(
            f"embedding.onnx_artifact_path cannot be read ({type(exc).__name__})."
        ) from exc
    except ValueError as exc:
        raise ValueError(
            f"the files in embedding.onnx_artifact_path are not the {MEMTOMEM_SMALL_MODEL} "
            "files this memtomem version expects (checksum mismatch); use the files released "
            "for this version."
        ) from exc
    return root


def onnxruntime_error() -> str | None:
    """Why the installed ONNX Runtime cannot run this model, or ``None``."""
    import onnxruntime  # type: ignore[import-untyped]

    installed = tuple(int(part) for part in onnxruntime.__version__.split(".")[:2])
    if installed >= MEMTOMEM_SMALL_MIN_ORT:
        return None
    needed = ".".join(map(str, MEMTOMEM_SMALL_MIN_ORT))
    return (
        f"{MEMTOMEM_SMALL_MODEL} needs onnxruntime {needed} or later, and "
        f"{onnxruntime.__version__} is installed. Upgrade onnxruntime, or choose another "
        "embedding.model."
    )


@lru_cache(maxsize=1)
def _text_embedding_class() -> Any:
    """Build the FastEmbed subclass on first load; FastEmbed is an optional extra."""
    from fastembed.common.model_description import (  # type: ignore[import-untyped]
        DenseModelDescription,
        ModelSource,
        PoolingType,
    )
    from fastembed.text.custom_text_embedding import (  # type: ignore[import-untyped]
        CustomTextEmbedding,
    )
    from tokenizers import Tokenizer

    class MemtomemSmallTextEmbedding(CustomTextEmbedding):  # type: ignore[misc]
        # Its own registries: the inherited ones are shared by every custom model.
        SUPPORTED_MODELS: list[Any] = []
        POSTPROCESSING_MAPPING: dict[str, Any] = {}

        def _load_tokenizer(self, model_dir: Path) -> None:
            tokenizer = Tokenizer.from_file(str(Path(model_dir) / "tokenizer.json"))
            tokenizer.enable_truncation(max_length=MEMTOMEM_SMALL_MAX_TOKENS)
            tokenizer.enable_padding(pad_id=tokenizer.token_to_id(_PAD), pad_token=_PAD)
            self.tokenizer = tokenizer
            self.special_token_to_id = {
                token.content: token_id
                for token_id, token in tokenizer.get_added_tokens_decoder().items()
                if token.special
            }

    MemtomemSmallTextEmbedding.add_model(
        DenseModelDescription(
            model=MEMTOMEM_SMALL_MODEL,
            # Required by FastEmbed, never fetched: the files come from a verified directory.
            sources=ModelSource(hf=MEMTOMEM_SMALL_MODEL),
            dim=MEMTOMEM_SMALL_DIMENSION,
            model_file="model.onnx",
            description="memtomem small multilingual embedder",
            license="",
            size_in_GB=0.048,
        ),
        pooling=PoolingType.MEAN,
        normalization=True,
    )
    return MemtomemSmallTextEmbedding


class MemtomemSmall:
    """Stands in for ``fastembed.TextEmbedding``, which keeps its model at ``.model``."""

    def __init__(self, snapshot: Path, cache_dir: Path, **options: Any) -> None:
        self.model = _text_embedding_class()(
            model_name=MEMTOMEM_SMALL_MODEL,
            cache_dir=str(cache_dir),
            specific_model_path=str(snapshot),
            # The quantized weights are a CPU format.
            providers=["CPUExecutionProvider"],
            **options,
        )

    def embed(self, documents: list[str], batch_size: int = 1) -> Iterable[Any]:
        """One text per run, whatever *batch_size* asks for.

        In a larger batch, shorter texts are padded, and padding moves the quantized
        model's vectors a little: over 280 texts of mixed length, batches of 4 to 32
        moved them by 0.0002 cosine on average (0.0006 at most) and changed about 2% of
        the five nearest neighbours. One per run was also the fastest.
        """
        yield from self.model.embed(documents, batch_size=1)
