"""Local ONNX embedding provider using fastembed."""

from __future__ import annotations

import asyncio
import functools
import logging
import threading
import time
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any, Sequence

from memtomem._settlement import settle_shielded
from memtomem.config import EmbeddingConfig
from memtomem.embedding.aliases import resolve_embedder_id
from memtomem.embedding.embeddinggemma import (
    DOCUMENT_PREFIX,
    QUERY_PREFIX,
    EmbeddingGemma2,
    embeddinggemma2_contract_error,
    embeddinggemma2_snapshot,
    is_embeddinggemma2,
)
from memtomem.embedding.fastembed_cache import resolve_fastembed_cache_dir
from memtomem.embedding.hub_locks import prepare_hub_locks
from memtomem.embedding.hub_telemetry import hub_telemetry_off
from memtomem.embedding.memtomem_small import (
    DOCUMENT_PREFIX as SMALL_DOCUMENT_PREFIX,
    QUERY_PREFIX as SMALL_QUERY_PREFIX,
    MemtomemSmall,
    is_memtomem_small,
    memtomem_small_contract_error,
    memtomem_small_snapshot,
    onnxruntime_error,
)
from memtomem.embedding.ort_telemetry import disable_ort_telemetry
from memtomem.errors import EmbeddingError, Mem2MemError, SearchDeadlineExceeded
from memtomem.embedding.profiles import E5_MODEL, e5_contract_error, is_e5, is_minilm

logger = logging.getLogger(__name__)

# Bulk ``embed_texts`` submits the inference in sub-batches of about this many
# texts per executor task (rounded to a whole multiple of ``onnx_batch_size``
# so ORT batch boundaries — and therefore padding shapes and float results —
# are identical to a single submission). Between sub-batches the single-worker
# executor drains any queued ``embed_query``, which is the search-time priority
# lane (#1804). At the default ``onnx_batch_size=8`` this is 32 texts = 4 ORT
# runs per task; the per-task ``model.embed`` re-entry cost was measured at
# ~+1.6% total (#653 benchmark, variant B vs C). Not config: ``onnx_batch_size``
# already tunes the slice indirectly, and the wait bound scales linearly.
_SUBBATCH_TARGET_TEXTS = 32


def _configure_tokenizer_limit(
    model: object, configured_limit: int
) -> tuple[object | None, int | None]:
    """Apply memtomem's safety cap to FastEmbed's tokenizer.

    FastEmbed does not expose a public sequence-length argument. Its
    ``TextEmbedding`` wrapper does expose the loaded tokenizer at
    ``model.model.tokenizer``; validate that pinned layout explicitly so a
    future FastEmbed change cannot silently restore bge-m3's 8192-token peak.
    ``configured_limit=0`` is the compatibility escape hatch and leaves the
    provider's tokenizer untouched.
    """

    inner_model = getattr(model, "model", None)
    tokenizer = getattr(inner_model, "tokenizer", None)
    truncation = getattr(tokenizer, "truncation", None)
    enable_truncation = getattr(tokenizer, "enable_truncation", None)

    if configured_limit == 0:
        if isinstance(truncation, dict):
            model_limit = truncation.get("max_length")
            if isinstance(model_limit, int) and not isinstance(model_limit, bool):
                return tokenizer, model_limit
        return tokenizer, None

    model_limit = truncation.get("max_length") if isinstance(truncation, dict) else None
    if (
        tokenizer is None
        or not callable(enable_truncation)
        or not isinstance(model_limit, int)
        or isinstance(model_limit, bool)
        or model_limit <= 0
    ):
        raise EmbeddingError.vetted(
            "FastEmbed tokenizer layout is incompatible with "
            "embedding.max_sequence_tokens; refusing unsafe ONNX fallback. "
            "Set embedding.max_sequence_tokens=0 to use the model limit explicitly."
        )

    applied_limit = min(model_limit, configured_limit)
    if applied_limit < model_limit:
        truncation_config = truncation if isinstance(truncation, dict) else {}
        try:
            enable_truncation(
                max_length=applied_limit,
                stride=truncation_config.get("stride", 0),
                strategy=truncation_config.get("strategy", "longest_first"),
                direction=truncation_config.get("direction", "right"),
            )
        except Exception as exc:
            raise EmbeddingError(f"Failed to configure FastEmbed tokenizer limit: {exc}") from exc
    return tokenizer, applied_limit


def _verify_cpu_mem_arena(model: object, requested: bool) -> None:
    """Verify FastEmbed applied the requested ORT CPU arena setting.

    FastEmbed accepts arbitrary keyword arguments. Without inspecting the
    loaded ORT session, a future layout/API change could silently ignore the
    memory-safety default and restore multi-GB retained RSS.
    """

    inner_model = getattr(model, "model", None)
    session = getattr(inner_model, "model", None)
    get_session_options = getattr(session, "get_session_options", None)
    if not callable(get_session_options):
        if requested:
            logger.warning(
                "FastEmbed session layout does not expose ORT arena state; "
                "continuing because embedding.onnx_cpu_mem_arena=true "
                "explicitly requests the ORT-compatible default"
            )
            return
        raise EmbeddingError.vetted(
            "FastEmbed session layout is incompatible with "
            "embedding.onnx_cpu_mem_arena; refusing unsafe ONNX fallback. "
            "Set embedding.onnx_cpu_mem_arena=true to use the ORT default explicitly."
        )

    try:
        actual = get_session_options().enable_cpu_mem_arena
    except Exception as exc:
        if requested:
            logger.warning("Could not verify the explicitly enabled ORT CPU memory arena: %s", exc)
            return
        raise EmbeddingError.vetted(
            "Could not verify embedding.onnx_cpu_mem_arena on the loaded "
            "FastEmbed session; refusing unsafe ONNX fallback. Set "
            "embedding.onnx_cpu_mem_arena=true to use the ORT default explicitly."
        ) from exc

    if not isinstance(actual, bool) or actual is not requested:
        raise EmbeddingError(
            "FastEmbed did not apply embedding.onnx_cpu_mem_arena "
            f"(requested={requested}, actual={actual!r}); refusing to continue.",
            public_message=(
                "FastEmbed did not apply embedding.onnx_cpu_mem_arena; refusing to continue."
            ),
        )


def _truncated_input_indexes(
    tokenizer: object | None,
    texts: list[str],
    max_sequence_tokens: int | None = None,
    *,
    add_special_tokens: bool = True,
) -> list[int]:
    """Return zero-based indexes truncated by the configured tokenizer.

    ``add_special_tokens`` must match how the model tokenizes for inference.
    A static model encodes without special tokens, so counting them here
    would report an input that fills the limit exactly as truncated.
    """

    if tokenizer is None:
        return []
    # Passed only when off, so tokenizer-like doubles need not accept it.
    special: dict[str, bool] = {} if add_special_tokens else {"add_special_tokens": False}
    encode = getattr(tokenizer, "encode", None)
    if callable(encode):
        truncated: list[int] = []
        try:
            # Encode one input at a time so warning detection does not retain
            # every token/overflow object for a whole file at once. FastEmbed
            # still performs its own batched tokenization for inference.
            for index, text in enumerate(texts):
                # Byte-level tokenizers cannot emit more tokens than ASCII
                # bytes plus special tokens. Skip exact preflight for the
                # common short-ASCII path, but keep it for non-ASCII and long
                # inputs where a chars/token heuristic could miss truncation.
                if (
                    max_sequence_tokens is not None
                    and text.isascii()
                    and len(text) + 8 <= max_sequence_tokens
                ):
                    continue
                if bool(getattr(encode(text, **special), "overflowing", ())):
                    truncated.append(index)
        except Exception as exc:
            raise EmbeddingError(f"FastEmbed tokenizer preflight failed: {exc}") from exc
        return truncated

    # Compatibility fallback for tokenizer-like test doubles and older
    # tokenizers APIs. The pinned FastEmbed path above exposes ``encode``.
    encode_batch = getattr(tokenizer, "encode_batch", None)
    if not callable(encode_batch):
        return []
    try:
        encodings = encode_batch(texts, **special)
    except Exception as exc:
        raise EmbeddingError(f"FastEmbed tokenizer preflight failed: {exc}") from exc
    return [
        index
        for index, encoding in enumerate(encodings)
        if bool(getattr(encoding, "overflowing", ()))
    ]


# Models FastEmbed 0.9.1 computes from ``model.safetensors`` with numpy instead
# of running an ONNX graph. They have no ORT session, so the arena check does
# not apply to them. Earlier FastEmbed loaded the same ids from ONNX exports, and
# an index built then is searched with vectors from the new implementation, so
# an id is listed only after both were compared on the same inputs (#3246: 13
# texts across the 512-token limit, largest element difference 1.2e-6). Stored
# lowercase; FastEmbed matches model names case-insensitively.
_VERIFIED_STATIC_MODELS = frozenset(
    {
        "minishlab/potion-base-8m",
        "minishlab/potion-retrieval-32m",
        "minishlab/potion-multilingual-128m",
    }
)


def _static_catalog_ids() -> frozenset[str]:
    """Lowercased ids FastEmbed serves as static models.

    Read from the class ``TextEmbedding`` itself routes by; the public
    ``list_supported_models`` is not implemented on it. Empty when FastEmbed
    has no such class or catalog, in which case the check after the load
    still refuses an unlisted static model.
    """
    try:
        from fastembed.text.static_embedding import (  # type: ignore[import-untyped]
            StaticTextEmbedding,
        )
    except ImportError:
        return frozenset()
    catalog = getattr(StaticTextEmbedding, "_list_supported_models", None)
    if not callable(catalog):
        return frozenset()
    return frozenset(str(getattr(desc, "model", "")).lower() for desc in catalog())


def _is_static_model(model: object) -> bool:
    try:
        from fastembed.text.static_embedding import (  # type: ignore[import-untyped]
            StaticTextEmbedding,
        )
    except ImportError:
        return False
    return isinstance(getattr(model, "model", None), StaticTextEmbedding)


def _unverified_static_model_error(model_id: str) -> EmbeddingError:
    return EmbeddingError.vetted(
        f"{model_id} is a FastEmbed static model that memtomem has not compared with the "
        "ONNX export earlier FastEmbed versions loaded under this name, so vectors already "
        "in the index may not match it. Choose another embedding.model and reindex."
    )


# FastEmbed raises when a model is registered twice, and both the embedder's
# load (a worker thread) and the readiness probe (the web event loop, #2585)
# register. Without the lock both can see the model missing and the loser raises.
_CUSTOM_MODELS_LOCK = threading.Lock()


def _register_custom_models_if_needed() -> None:
    """Register models that fastembed >=0.4 dropped from its built-in catalog.

    fastembed's ``TextEmbedding`` no longer ships ``BAAI/bge-m3`` (the
    model type split across dedicated classes none of which currently host
    it). Re-register it from the official HF ONNX export so existing installs
    keep working without changing the user-facing model name.
    """
    with _CUSTOM_MODELS_LOCK:
        _register_custom_models_locked()


def _register_custom_models_locked() -> None:
    from fastembed import TextEmbedding  # type: ignore[import-untyped]
    from fastembed.common.model_description import (  # type: ignore[import-untyped]
        ModelSource,
        PoolingType,
    )

    registered = {m.get("model") for m in TextEmbedding.list_supported_models()}
    if E5_MODEL not in registered:
        TextEmbedding.add_custom_model(
            model=E5_MODEL,
            pooling=PoolingType.MEAN,
            normalization=True,
            sources=ModelSource(hf=E5_MODEL),
            dim=384,
            model_file="onnx/model.onnx",
            size_in_gb=0.49,
        )
    if "BAAI/bge-m3" not in registered:
        TextEmbedding.add_custom_model(
            model="BAAI/bge-m3",
            pooling=PoolingType.CLS,
            normalization=True,
            sources=ModelSource(hf="BAAI/bge-m3"),
            dim=1024,
            model_file="onnx/model.onnx",
            additional_files=["onnx/model.onnx_data"],
            size_in_gb=2.3,
        )


def _role_prefix(model: str, *, query: bool) -> str:
    """What the model expects in front of a query or a document."""
    if is_e5(model):
        return "query: " if query else "passage: "
    if is_embeddinggemma2(model):
        return QUERY_PREFIX if query else DOCUMENT_PREFIX
    if is_memtomem_small(model):
        return SMALL_QUERY_PREFIX if query else SMALL_DOCUMENT_PREFIX
    return ""


class OnnxEmbedder:
    """Embedding provider backed by fastembed (ONNX Runtime).

    Runs entirely on the CPU — no external server or GPU required.
    Install the optional dependency: ``pip install memtomem[onnx]``
    """

    # ORT ``session.run`` is CPU-bound: concurrent runs time-slice the same
    # cores (the intra-op pool, ``EmbeddingConfig.threads``, is the real
    # throughput limit) while each in-flight run allocates its own activation
    # memory — 8 concurrent runs drove RSS to ~31 GB on a 1.2 MB corpus
    # (#1783). Advertise 1 so the index engine serializes per-file embedding;
    # the dedicated single-worker executor below is the matching hard
    # guarantee. Same don't-saturate-the-machine rationale as the
    # ``threads=4`` default (#640).
    preferred_concurrency = 1
    # Optional duck-typed capability consumed by IndexEngine. Keeping it out
    # of EmbeddingProvider preserves structural compatibility for existing
    # fakes and out-of-tree providers while allowing path/index-only warning
    # context for truncation events.
    supports_input_context = True

    def __init__(self, config: EmbeddingConfig, *, expected_artifact: str | None = None) -> None:
        self._config = config
        # The manifest hash in the identity this embedder was built under. The
        # model loads on first use, so the files can be replaced before that
        # (#4445). Never rebound: ``apply_current`` compares with it.
        self.expected_artifact = expected_artifact
        # Runtime-mutable and deliberately detached from ``_config``. Config
        # writers mutate/replace their candidate object before persistence;
        # inference must not observe a rejected candidate through a shared
        # reference. The setter is called only after a successful update.
        self._onnx_batch_size = config.onnx_batch_size
        self._model: object | None = None  # fastembed.TextEmbedding
        self._tokenizer: object | None = None
        self._active_max_sequence_tokens: int | None = None
        # Whether the loaded model tokenizes with special tokens for inference;
        # the truncation preflight has to count the same way.
        self._tokenizer_special_tokens = True
        # Observability flags read by ``GET /api/system/model-readiness``.
        # Plain attribute reads/writes — bool/Optional[str] assignment is
        # atomic under CPython, and the readiness endpoint is allowed to
        # observe transient states without taking a lock.
        self._loading: bool = False
        self._load_error: str | None = None
        # Serializes the first load: the MCP request path and the opt-in
        # warmup task (#1621) can race into ``_get_model`` from different
        # threads — without the lock both would construct (and download)
        # the model. ``_closed`` is set under this same lock by ``close()``
        # so that *every* load path (inference on ``_infer_executor``, warmup
        # on the default executor) observes teardown and refuses to resurrect
        # the model after close — see ``_get_model`` / ``close``.
        self._load_lock = threading.Lock()
        self._closed = False
        # Loop-side early latch, set synchronously by ``close()`` before it
        # queues ``_close_sync`` — ``_closed`` above is the worker-side latch
        # under ``_load_lock``. The sub-batch loop in ``embed_texts`` checks
        # this before every slice submission so a bulk call spanning teardown
        # fails fast with a typed error instead of racing ``cancel_futures``.
        self._closing = False
        # Dedicated single-worker executor: the hard cap on concurrent ONNX
        # inference, matching ``preferred_concurrency`` above. The engine's
        # asyncio semaphore is only the normal-path scheduler — cancelling a
        # coroutine awaiting the inference frees the async slot immediately
        # but cannot stop an already-running ``session.run``, so a follow-up
        # run could otherwise start a second inference alongside the
        # abandoned one and recreate the memory amplification (#1783).
        #
        # Why a dedicated executor rather than ``asyncio.to_thread`` +
        # a threading semaphore: with ``max_workers=1`` the executor *is* the
        # serialization, and it is cancellation-aware in the way the shared
        # default executor is not. A queued inference whose awaiting task is
        # cancelled has its future cancelled *before it starts* and never
        # runs; only the one already-executing run continues (it holds the
        # lone worker), so the cap holds without cancelled work piling up as
        # blocked threads in the process-wide default pool.
        #
        # ``embed_query`` (search-time) also flows through this executor —
        # never as an extra concurrent ``session.run`` (that extra run was
        # part of the #1783 problem). Its wait is bounded by sub-batch
        # submission (#1804): bulk ``embed_texts`` splits a file into
        # ``_SUBBATCH_TARGET_TEXTS``-sized slices and awaits each before
        # submitting the next, so at most ONE bulk slice is ever queued per
        # bulk caller. The worker pulls the next FIFO item the instant a
        # slice finishes — without waiting for the event loop — so a queued
        # query runs before the bulk caller can submit its next slice.
        # Wait bound: the remainder of the in-flight slice, plus one queued
        # slice per *other* active bulk caller (the engine gates its bulk to
        # one stream via ``embed_sem``; the ungated callers — dedup, export,
        # langgraph store — are rare and each contributes at most one slice),
        # plus any earlier-queued queries. An unbounded query stream could
        # starve bulk indefinitely; realistic search rates make that a
        # non-issue and no anti-starvation machinery is warranted.
        self._infer_executor = ThreadPoolExecutor(
            max_workers=self.preferred_concurrency, thread_name_prefix="onnx-embed"
        )

    def _get_model(self) -> object:
        """Lazily initialise the fastembed model (downloads on first use).

        Double-checked lock so concurrent first-callers (request path vs
        warmup) share a single construction.
        """
        if self._model is not None:
            return self._model
        with self._load_lock:
            if self._model is not None:
                return self._model
            if self._closed:
                # close() ran (or is running) — refuse to construct a model
                # that would outlive teardown. Checked under ``_load_lock`` so
                # it serializes with close()'s own clear: whichever wins, the
                # loser sees a consistent state and no orphaned ORT session
                # survives close (#1792 review, #206).
                raise EmbeddingError.vetted("ONNX embedder is closed")
            # Everything that can fail on the way to a model is inside the
            # guarded load, so readiness reports it as an error rather than
            # ``cold`` (#2586): the fastembed import, custom registration,
            # artifact verification and the pinned snapshot fetches.
            self._loading = True
            self._load_error = None
            try:
                # The validator enforces this at construction; a field
                # assigned afterwards skips it and must not load E5 under
                # another model's dimension or budget (#2602).
                contract_error = (
                    e5_contract_error(
                        self._config.model, self._config.dimension, self._config.max_sequence_tokens
                    )
                    or embeddinggemma2_contract_error(
                        self._config.model, self._config.dimension, self._config.onnx_variant
                    )
                    or memtomem_small_contract_error(
                        self._config.model,
                        self._config.dimension,
                        self._config.max_sequence_tokens,
                        self._config.onnx_variant,
                    )
                )
                if contract_error:
                    raise EmbeddingError.vetted(contract_error)
                try:
                    from fastembed import TextEmbedding  # type: ignore[import-untyped]
                except ImportError as exc:
                    raise EmbeddingError.vetted(
                        "fastembed is required for the ONNX embedding provider. "
                        "Install it with: pip install memtomem[onnx]"
                    ) from exc

                _register_custom_models_if_needed()
                model_id = resolve_embedder_id(self._config.model)
                # Refused before the constructor below, which would download it.
                if model_id.lower() in _static_catalog_ids() - _VERIFIED_STATIC_MODELS:
                    raise _unverified_static_model_error(model_id)
                model_options: dict[str, Any] = {}
                if self._config.onnx_variant != "fp32":
                    from fastembed.common.model_description import ModelSource, PoolingType
                    from memtomem.embedding.profiles import (
                        ArtifactChangedError,
                        artifact_manifest,
                    )

                    try:
                        artifact_manifest(
                            self._config.onnx_artifact_path,
                            model_id,
                            self._config.onnx_variant,
                            expected_digest=self.expected_artifact,
                        )
                    except ArtifactChangedError as exc:
                        raise EmbeddingError.vetted(
                            "The ONNX artifact files changed after this process started, so the "
                            "model was not loaded. Restart this process to use the new files."
                        ) from exc
                    custom_id = model_id + ":" + self._config.onnx_variant
                    if custom_id not in {m["model"] for m in TextEmbedding.list_supported_models()}:
                        TextEmbedding.add_custom_model(
                            model=custom_id,
                            pooling=PoolingType.MEAN
                            if is_e5(self._config.model)
                            else PoolingType.CLS,
                            normalization=True,
                            sources=ModelSource(hf=model_id),
                            dim=self.dimension,
                            model_file="model.onnx",
                        )
                    model_id = custom_id
                    model_options["specific_model_path"] = str(
                        Path(self._config.onnx_artifact_path).expanduser().resolve()
                    )
                    # INT8 artifacts are exported and checksum-gated per CPU
                    # architecture (``artifact_manifest`` refuses a variant that
                    # does not match ``platform.machine()``), so handing one to a
                    # GPU provider is never right. FP32 deliberately does *not*
                    # pin a provider: fastembed's ``_load_onnx_model`` only reaches
                    # its ``cuda == Device.AUTO and cuda_available`` branch when
                    # ``providers`` is None, so passing one here would silently
                    # drop an existing onnxruntime-gpu install back to CPU.
                    model_options["providers"] = ["CPUExecutionProvider"]
                # threads=0 → leave ORT default (all physical cores); threads>0 caps
                # the intra-op pool so seeding doesn't saturate the machine.
                threads = self._config.threads or None
                cache_dir = resolve_fastembed_cache_dir()
                prepare_hub_locks(cache_dir)
                logger.info(
                    "Loading ONNX embedding model %s (threads=%s, cpu_mem_arena=%s, cache_dir=%s) …",
                    model_id,
                    threads if threads is not None else "ORT default",
                    self._config.onnx_cpu_mem_arena,
                    cache_dir,
                )
                # The pinned fetches run inside the guarded load: FastEmbed
                # used to download in its constructor below, so a cold fetch
                # must still read as loading and a failed one as a load error
                # (#2586 for E5, #2584 for MiniLM).
                if is_e5(self._config.model) and self._config.onnx_variant == "fp32":
                    from memtomem.embedding.profiles import e5_snapshot

                    model_options["specific_model_path"] = str(e5_snapshot())
                if is_minilm(self._config.model) and self._config.onnx_variant == "fp32":
                    from memtomem.embedding.profiles import minilm_snapshot

                    model_options["specific_model_path"] = str(minilm_snapshot())
                # A cache miss downloads from the Hub inside this constructor (#2552).
                disable_ort_telemetry()
                model: Any
                if is_embeddinggemma2(self._config.model):
                    model = EmbeddingGemma2(
                        embeddinggemma2_snapshot(cache_dir),
                        cache_dir,
                        threads=threads,
                        enable_cpu_mem_arena=self._config.onnx_cpu_mem_arena,
                    )
                elif is_memtomem_small(self._config.model):
                    if runtime_error := onnxruntime_error():
                        raise EmbeddingError.vetted(runtime_error)
                    try:
                        snapshot = memtomem_small_snapshot(self._config.onnx_artifact_path)
                    except ValueError as exc:
                        raise EmbeddingError.vetted(str(exc)) from exc
                    model = MemtomemSmall(
                        snapshot,
                        cache_dir,
                        threads=threads,
                        enable_cpu_mem_arena=self._config.onnx_cpu_mem_arena,
                    )
                else:
                    with hub_telemetry_off():
                        model = TextEmbedding(
                            model_name=model_id,
                            threads=threads,
                            cache_dir=str(cache_dir),
                            enable_cpu_mem_arena=self._config.onnx_cpu_mem_arena,
                            **model_options,
                        )
                static = _is_static_model(model)
                if static and model_id.lower() not in _VERIFIED_STATIC_MODELS:
                    raise _unverified_static_model_error(model_id)
                if not static:
                    _verify_cpu_mem_arena(model, self._config.onnx_cpu_mem_arena)
                tokenizer, active_limit = _configure_tokenizer_limit(
                    model, self._config.max_sequence_tokens
                )
                self._tokenizer_special_tokens = not static
                self._tokenizer = tokenizer
                self._active_max_sequence_tokens = active_limit
                self._model = model
            except Exception as exc:
                self._load_error = str(exc)
                raise
            finally:
                self._loading = False
            return self._model

    @property
    def dimension(self) -> int:
        return self._config.dimension

    @property
    def model_name(self) -> str:
        return self._config.model

    @property
    def onnx_batch_size(self) -> int:
        return self._onnx_batch_size

    def set_onnx_batch_size(self, value: int) -> None:
        """Atomically publish a validated runtime inference batch size."""
        if isinstance(value, bool) or not isinstance(value, int) or not 1 <= value <= 256:
            raise ValueError("onnx_batch_size must be an integer between 1 and 256")
        self._onnx_batch_size = value

    @staticmethod
    def _subbatch_for(batch_size: int) -> int:
        """Texts per executor task: ``_SUBBATCH_TARGET_TEXTS`` rounded to a
        whole multiple of ``batch_size`` so slicing never moves an ORT batch
        boundary. Pure function of its argument — ``embed_texts`` snapshots
        the batch size once and derives both the slice width and the
        per-slice inference batch from that one value, so a concurrent
        ``set_onnx_batch_size`` applies to the *next* call, never mid-file.
        """
        return batch_size * max(1, _SUBBATCH_TARGET_TEXTS // batch_size)

    def _embed_sync(
        self,
        texts: list[str],
        on_progress: Callable[[int, int], None] | None = None,
        source_path: str | None = None,
        chunk_indices: list[int] | None = None,
        *,
        batch_size: int | None = None,
        refuse_truncation: bool = False,
        deadline: float | None = None,
    ) -> list[list[float]]:
        """Run inference synchronously — submitted to ``_infer_executor``.

        ``deadline`` (a ``time.monotonic()`` instant, from a search's
        ``deadline_ms``) is checked once, when the slice starts: a slice that
        waited in the executor queue past it raises ``SearchDeadlineExceeded``
        without running, and a slice that started runs to completion.

        The single-worker executor serializes these calls, so there is no
        in-body lock: concurrency is bounded by the pool size, not by this
        method. When ``on_progress`` is provided, iterate fastembed's
        generator and fire after each yielded vector. The callback runs on
        the worker thread; callers on an asyncio loop wrap it with
        ``loop.call_soon_threadsafe`` (see ``embed_texts``).
        """
        if deadline is not None and time.monotonic() >= deadline:
            raise SearchDeadlineExceeded(
                "search deadline exceeded before the query embedding started; "
                "no results were returned"
            )
        model = self._get_model()
        if batch_size is None:
            # Direct callers only — ``embed_texts`` always passes its
            # entry snapshot so every slice of one call shares one value.
            batch_size = self._onnx_batch_size
        truncated = _truncated_input_indexes(
            self._tokenizer,
            texts,
            self._active_max_sequence_tokens,
            add_special_tokens=self._tokenizer_special_tokens,
        )
        # Refusal is an *ingress* policy: the chunker guarantees the budget, so
        # an over-length passage means the budget was bypassed and the stored
        # vector would silently misrepresent the text. Queries take the opposite
        # branch — every query caller wraps embedding in a broad ``except`` that
        # degrades to BM25-only ("Dense search unavailable"), so raising there
        # converts a visible truncation warning into an invisible capability
        # loss. Truncate and warn instead; the caller still gets a usable
        # vector for the prefix.
        if truncated and refuse_truncation:
            raise EmbeddingError.vetted(
                f"{'E5' if is_e5(self._config.model) else self._config.model} input exceeds "
                f"512 tokens including its role prefix ({len(truncated)} inputs); "
                "split/reindex the source using the model chunk profile"
            )
        if truncated:
            display_indices = chunk_indices or [index + 1 for index in range(len(texts))]
            labels = [display_indices[index] for index in truncated]
            shown_labels = labels[:20]
            omitted = len(labels) - len(shown_labels)
            label_summary = f"{shown_labels}"
            if omitted:
                label_summary += f" (+{omitted} more)"
            logger.warning(
                "ONNX embedding truncated %d input(s) to %s tokens (source=%s, %s=%s)",
                len(truncated),
                self._active_max_sequence_tokens or "model limit",
                source_path or "<direct>",
                "chunks" if source_path is not None else "inputs",
                label_summary,
            )

        # One FastEmbed generator call retains the low-overhead streaming
        # path, while its public ``batch_size`` argument bounds each ORT
        # session.run. This avoids the former implicit FastEmbed default 256.
        if on_progress is None:
            return [vec.tolist() for vec in model.embed(texts, batch_size=batch_size)]
        total = len(texts)
        out: list[list[float]] = []
        for vec in model.embed(texts, batch_size=batch_size):
            out.append(vec.tolist())
            on_progress(len(out), total)
        return out

    async def embed_texts(
        self,
        texts: Sequence[str],
        *,
        on_progress: Callable[[int, int], None] | None = None,
        source_path: str | None = None,
        chunk_indices: Sequence[int] | None = None,
        _query: bool = False,
        _probe: bool = False,
        _deadline: float | None = None,
    ) -> list[list[float]]:
        if not texts:
            return []
        text_list = list(texts)
        prefix = _role_prefix(self._config.model, query=_query)
        if prefix:
            text_list = [prefix + text for text in text_list]
        total = len(text_list)
        index_list = list(chunk_indices) if chunk_indices is not None else None
        if index_list is not None and len(index_list) != total:
            raise EmbeddingError.vetted(
                f"chunk_indices has {len(index_list)} entries for {total} embedding inputs"
            )

        loop = asyncio.get_running_loop()
        # One snapshot shapes the whole call: both the slice width and every
        # slice's inference batch derive from it, so ORT batch boundaries are
        # identical to a single submission (numerical parity — fastembed pads
        # per batch, so moved boundaries could shift float results) and a
        # concurrent ``set_onnx_batch_size`` applies to the next call only.
        # memtomem's own model always runs one text at a time, so its slices must not
        # grow with the setting: a queued query would wait for all of them.
        small = is_memtomem_small(self._config.model)
        batch_size = 1 if small else self._onnx_batch_size
        # Both models' chunkers keep passages inside 512 tokens.
        chunk_profile = is_e5(self._config.model) or small
        sub = (
            max(batch_size, (8 // batch_size) * batch_size)
            if chunk_profile
            else self._subbatch_for(batch_size)
        )

        _thread_cb: Callable[[int, int], None] | None = None
        if on_progress is not None:
            # ``_embed_sync`` runs in a worker thread but ``on_progress``
            # (e.g. ``queue.put_nowait`` into the SSE stream) is
            # event-loop-bound and not thread-safe. Wrap with
            # ``call_soon_threadsafe`` and throttle to at most ~20 ticks per
            # file so a 1000-text input doesn't fire 1000 cross-thread hops.
            # Throttle state spans all slices: ``done`` is translated to the
            # file-global count per slice, so ticks stay monotonic and the
            # final slice's last yield is ``done == total`` — the unthrottled
            # final tick the SSE "(N/N)" render contract requires.
            last_reported = [0]
            step = max(1, total // 20)
            progress_warned = [False]

            def _safe_on_progress(done: int, t: int) -> None:
                try:
                    on_progress(done, t)
                except Exception:
                    if not progress_warned[0]:
                        progress_warned[0] = True
                        logger.debug(
                            "on_progress raised; further failures silenced",
                            exc_info=True,
                        )

            def _thread_cb(done: int, t: int) -> None:
                # Throttle thread→loop hops; always emit the final tick so
                # the SSE consumer's "(N/N)" final-render contract holds.
                if done - last_reported[0] < step and done != t:
                    return
                last_reported[0] = done
                try:
                    loop.call_soon_threadsafe(_safe_on_progress, done, t)
                except RuntimeError:
                    # Event loop is closed (shutdown / cancel). Drop the
                    # tick — embedding work itself continues unaffected.
                    pass

        # Submit the inference in sub-batches, awaiting each before
        # submitting the next, so the single-worker executor's FIFO queue
        # drains any ``embed_query`` between slices (#1804 — see the
        # executor comment in ``__init__`` for the wait bound). Never
        # pre-submit slices: at most one bulk slice may be queued per
        # caller or the priority lane degrades to whole-file waits.
        # A slice failure fails the whole call (partial results discarded —
        # unchanged file-level semantics); cancelling the awaiting coroutine
        # stops after the in-flight slice (remaining slices are never
        # submitted), and a queued slice's future is cancelled before it
        # starts, so the #1792 serialization/cancellation contract holds
        # per slice.
        results: list[list[float]] = []
        try:
            for offset in range(0, total, sub):
                if self._closing:
                    # close() latched (loop-side, synchronous) — fail fast
                    # with a typed error rather than racing the teardown's
                    # cancel_futures over the next submission.
                    raise EmbeddingError.vetted("ONNX embedder is closing")
                slice_texts = text_list[offset : offset + sub]
                if index_list is not None:
                    slice_indices = index_list[offset : offset + sub]
                else:
                    # Synthesize file-global labels so truncation warnings
                    # from later slices don't restart numbering at 1. The
                    # warning itself now fires per slice (its scan lives in
                    # ``_embed_sync``), so a heavily-truncated file logs up
                    # to one WARNING per slice instead of one per file, and
                    # the ``[:20]`` label cap applies per slice.
                    slice_indices = list(range(offset + 1, offset + 1 + len(slice_texts)))
                cb: Callable[[int, int], None] | None = None
                if _thread_cb is not None:
                    file_cb = _thread_cb

                    def cb(done: int, _t: int, _off: int = offset, _cb=file_cb) -> None:
                        _cb(_off + done, total)

                results.extend(
                    await loop.run_in_executor(
                        self._infer_executor,
                        functools.partial(
                            self._embed_sync,
                            slice_texts,
                            cb,
                            source_path,
                            slice_indices,
                            batch_size=batch_size,
                            refuse_truncation=chunk_profile and not (_query or _probe),
                            **({"deadline": _deadline} if _deadline is not None else {}),
                        ),
                    )
                )
        except (EmbeddingError, SearchDeadlineExceeded):
            raise
        except Exception as exc:
            # A memtomem error raised on the way to the model (the optional
            # dependency check, for one) keeps its vetted text for callers.
            public = exc.public_message if isinstance(exc, Mem2MemError) else None
            raise EmbeddingError(f"ONNX embedding failed: {exc}", public_message=public) from exc
        return results

    async def embed_probe(self, text: str) -> list[float]:
        """Embed document text for a similarity lookup whose vector is never stored.

        Passage role, so it lands where the stored rows are; truncation allowed,
        because the refusal in ``_embed_sync`` protects *stored* vectors and a
        probe that raised would turn an over-budget check into "nothing found".
        Reached through ``embedding.probe.embed_document_probe`` (#2461).
        """
        if not text or not text.strip():
            raise EmbeddingError.vetted("Probe text cannot be empty")
        embeddings = await self.embed_texts([text], _probe=True)
        if not embeddings:
            raise EmbeddingError.vetted("No embeddings returned for probe")
        return embeddings[0]

    # The search pipeline passes ``deadline`` only to embedders that say they
    # take it; the others keep their one-argument ``embed_query``.
    supports_query_deadline = True

    async def embed_query(self, query: str, *, deadline: float | None = None) -> list[float]:
        """``deadline``: see ``_embed_sync`` — a queued slice past it never runs."""
        if not query or not query.strip():
            raise EmbeddingError.vetted("Query text cannot be empty")
        embeddings = await self.embed_texts([query], _query=True, _deadline=deadline)
        if not embeddings:
            raise EmbeddingError.vetted("No embeddings returned for query")
        return embeddings[0]

    async def close(self) -> None:
        # Teardown runs entirely in ``_close_sync`` on a worker thread, off
        # the event loop, so the blocking ``_load_lock`` acquire / executor
        # drain never stall the loop. ``settle_shielded`` owns the settlement
        # contract, shared with ``server/warmup.py`` so the two paths can't
        # drift (#1803, #1806): every await on the teardown future is
        # shielded — cancellation of the awaiting task, first or repeated,
        # can never cancel a still-queued ``_close_sync`` before it starts
        # (which would leave the model and executor alive; an already-running
        # worker can't be interrupted anyway). Once teardown settles, the
        # first cancellation (message included) is re-raised; a teardown
        # failure after cancellation is logged instead of displacing it.
        # Latch synchronously on the event-loop thread, before the first
        # await: the sub-batch loop in ``embed_texts`` reads this between
        # awaits on the same thread, so once close() is called no further
        # slice is ever submitted — deterministically, independent of when
        # the queued ``_close_sync`` below actually starts. Never reset;
        # resolve the loop first so a (contract-violating) non-async caller
        # gets its RuntimeError without poisoning the one-way latch.
        loop = asyncio.get_running_loop()
        self._closing = True
        future = loop.run_in_executor(None, self._close_sync)
        await settle_shielded(future, what="ONNX embedder teardown")

    def _close_sync(self) -> None:
        # Latch closed and drop the model under ``_load_lock`` — the same lock
        # every ``_get_model`` load path takes. This is what makes teardown
        # complete for *all* loaders, not just inference on ``_infer_executor``:
        #   * A loader mid-construction (inference or warmup on the default
        #     executor) holds the lock, so this blocks until it has assigned
        #     ``_model``; we then null it — its assignment strictly
        #     happens-before our clear, no resurrection.
        #   * A loader that arrives after sees ``_closed`` and refuses.
        # Then drain the inference executor: cancel_futures drops queued work,
        # wait=True joins the one running inference. Finally force-collect —
        # the ORT InferenceSession holds an mmap + thread-local arenas that on
        # Windows can outlive ``_model = None`` long enough to fail pytest's
        # tmp_path rmtree with WinError 183 (#206).
        import gc

        with self._load_lock:
            self._closed = True
            self._model = None
            self._tokenizer = None
            self._active_max_sequence_tokens = None
        self._infer_executor.shutdown(wait=True, cancel_futures=True)
        gc.collect()
